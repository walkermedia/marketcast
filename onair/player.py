"""Playout: walks the day log, segues songs, honours timed items, logs what aired.

Audio runs at 48 kHz stereo float32. The output asks for audio at real-time pace; a
mixer thread works ~150 ms ahead into a small FIFO so database work never makes
the output wait.

Segues: each song starts at its cue-in. When the playing song reaches its segue
marker, the next item starts at once, and the outgoing song plays on under it to its
cue-out (its fade), cut off with a short fade if that would run longer than
`max_overlap_s`. Notes are skipped over, cues fire their action, a stop halts
automation until someone presses Play.

Modes: auto (continuous) or manual (each song plays out, and the next waits for
Play). Next skips: whatever is playing fades fast and the next item starts. Timing:
soft items are honoured at the next segue once their time has passed (skipping what
was waiting before them), hard items cut in at their time with a fade.

Hour format (settings "hours"): music runs from a set start (e.g. :06:00, after news)
to a set end (e.g. :59:50, before the legal ID) and the rest of the hour is silent.
The first song of the hour starts on the start mark to the sample. Each song is
time-scaled (faster or slower, same pitch, within `max_stretch_pct`) so the hour's
remaining songs end exactly on the end mark; the rate is worked out afresh as each
song starts, so live edits and skips are absorbed. Whatever is still playing at the
end mark fades out.
"""
from __future__ import annotations

import collections
import logging
import queue
import threading
import time

import numpy as np

from marketcast.audio import decode_file

from .logs import parse_mmss
from .stretch import Stretcher

log = logging.getLogger("onair.player")

SR = 48000
BLOCK = 960                      # 20 ms mixer blocks
AHEAD = int(0.15 * SR)           # FIFO depth the mixer keeps


class Voice:
    __slots__ = ("item", "song", "data", "pos", "end", "segue", "gain", "fade", "fade_to", "fade_step",
                 "cut_at", "cut_frames", "triggered", "play_id", "started", "ended_by", "start_frame", "rate", "st")

    def __init__(self, item: dict, song: dict, data: np.ndarray, gain: float, started: float):
        self.item, self.song, self.data = item, song, data
        n = data.shape[0]
        cue_in = int((song.get("cue_in") or 0) * SR)
        self.end = min(n, int(song["cue_out"] * SR)) if song.get("cue_out") else n
        self.pos = min(max(0, cue_in), max(0, self.end - 1))
        seg = int(song["segue"] * SR) if song.get("segue") else self.end
        self.segue = min(max(seg, self.pos), self.end)
        self.gain = gain
        self.fade, self.fade_to, self.fade_step = 1.0, 1.0, 0.0
        self.cut_at = None
        self.cut_frames = 0
        self.triggered = False
        self.play_id = None
        self.started = started
        self.ended_by = None
        self.start_frame = self.pos
        self.rate, self.st = 1.0, None

    def set_rate(self, rate: float) -> None:
        """Play faster (>1) or slower (<1) at the same pitch, from here on."""
        self.rate = rate
        self.st = Stretcher(self.data, self.pos, rate) if rate != 1.0 else None

    def out_frames(self, to: int) -> int:
        """Output frames until the input reaches `to`."""
        d = to - self.pos
        return d if self.st is None else int(np.ceil(d / self.rate))

    def read(self, k: int) -> np.ndarray:
        if self.st is None:
            seg = self.data[self.pos:self.pos + k].astype(np.float32) * (1.0 / 32768.0)
            self.pos += k
            return seg
        seg = self.st.read(k)
        self.pos = int(round(self.st.pos))
        return seg

    def fade_out(self, seconds: float, why: str | None = None):
        frames = max(1, int(seconds * SR))
        self.fade_to = 0.0
        self.fade_step = max(self.fade_step, self.fade / frames)
        if why and not self.ended_by:
            self.ended_by = why


def _limit(x: np.ndarray) -> np.ndarray:
    """Soft limiter above -1 dBFS (catches peaks after levelling and overlaps)."""
    t = 0.891
    a = np.abs(x)
    over = a > t
    if over.any():
        x = x.copy()
        x[over] = np.sign(x[over]) * (t + (1 - t) * np.tanh((a[over] - t) / (1 - t)))
    return x


class Player:
    def __init__(self, db, logs, library, on_cue=None, clock=None):
        self.db = db
        self.logs = logs
        self.library = library
        self.on_cue = on_cue
        self.clock = clock                       # tests: a fake time source
        self.lock = threading.RLock()
        self.voices: list[Voice] = []
        self.main: Voice | None = None
        self.pointer: dict | None = None         # the log item most recently started
        self.running = True
        self.waiting = False                     # manual mode: next item waits for Play
        self.stop_after = False
        self.stopped_reason = None
        self.idle_reason = None
        self.requests: collections.deque = collections.deque()
        self.frames = 0
        self.underruns = 0
        self.events: collections.deque = collections.deque(maxlen=200)
        self.cache: dict[int, object] = {}       # song_id -> int16 array | Exception
        self._want: set[int] = set()
        self._prefetch_q: queue.Queue = queue.Queue()
        self._timed = []                          # [(epoch, item_id, timing)]
        self._timed_ver = -1
        self._next_hard_check = 0
        self._retry_at = 0.0
        self._fifo: collections.deque = collections.deque()
        self._fifo_frames = 0
        self.processor = None            # onair.processing.Processor when processing covers everything
        self._fifo_lock = threading.Lock()
        self._fifo_cv = threading.Condition(self._fifo_lock)
        self.stop = threading.Event()

    # ------------------------------------------------------------ helpers
    def settings(self) -> dict:
        return self.db.settings()

    def now(self) -> float:
        if self.clock:
            return self.clock()
        return time.time() + self._fifo_frames / SR

    def event(self, text: str, level: str = "info"):
        self.events.appendleft({"t": time.time(), "level": level, "text": text})
        (log.warning if level == "warn" else log.info)("%s", text)

    def _order_after(self, a: dict, b: dict | None) -> bool:
        return b is None or (a["day"], a["pos"]) > (b["day"], b["pos"])

    # ------------------------------------------------------------ start-up
    def restore(self) -> None:
        """After a restart: close what was on air, and pick up where the log is now."""
        now = time.time()
        for r in self.db.q("SELECT id, started, length FROM plays WHERE ended IS NULL"):
            secs = min(r["length"] or 0, now - r["started"]) if r["length"] else now - r["started"]
            self.db.x("UPDATE plays SET ended = ?, seconds = ?, ended_by = 'restart' WHERE id = ?",
                      (r["started"] + secs, round(secs, 1), r["id"]))
        self.db.x("UPDATE items SET state = 'played' WHERE state = 'playing'")
        last = self.db.one("SELECT id FROM items WHERE aired IS NOT NULL AND aired > ? ORDER BY aired DESC LIMIT 1",
                           (now - 2 * 86400,))
        self.pointer = self.logs.get(last["id"]) if last else None
        s = self.settings()
        self.running = s.get("autostart", True) is not False

    # ------------------------------------------------------------ control (from the API)
    def request(self, what: str, **kw) -> None:
        with self.lock:
            self.requests.append((what, kw))

    def set_mode(self, mode: str) -> None:
        if mode not in ("auto", "manual"):
            raise ValueError("mode must be auto or manual")
        self.db.save_settings({"mode": mode})
        self.event(f"Mode: {mode}")

    # ------------------------------------------------------------ the audio side
    def pull(self, n: int) -> np.ndarray:
        """Called by the output at real-time pace."""
        out = np.zeros((n, 2), np.float32)
        got = 0
        with self._fifo_cv:
            while got < n and self._fifo:
                blk = self._fifo[0]
                k = min(n - got, blk.shape[0])
                out[got:got + k] = blk[:k]
                if k == blk.shape[0]:
                    self._fifo.popleft()
                else:
                    self._fifo[0] = blk[k:]
                got += k
                self._fifo_frames -= k
            self._fifo_cv.notify()
        if got < n and self.frames > SR:
            self.underruns += 1
        return out

    def run_mixer(self) -> None:
        """Thread: keep the FIFO about AHEAD frames deep."""
        while not self.stop.is_set():
            with self._fifo_cv:
                while self._fifo_frames >= AHEAD and not self.stop.is_set():
                    self._fifo_cv.wait(0.05)
            try:
                blk = self.render(BLOCK)
            except Exception:  # noqa: BLE001 - never let the mixer die: log, play silence, carry on
                log.exception("mixer error")
                blk = np.zeros((BLOCK, 2), np.float32)
                time.sleep(0.02)
            proc = self.processor
            if proc is not None:
                try:
                    blk = proc.process(blk)
                except Exception:  # noqa: BLE001 - unprocessed audio beats silence
                    log.exception("processing error")
            with self._fifo_cv:
                self._fifo.append(blk)
                self._fifo_frames += blk.shape[0]

    def render(self, n: int) -> np.ndarray:
        out = np.zeros((n, 2), np.float32)
        done = 0
        with self.lock:
            while done < n:
                self._events()
                step = n - done
                for v in self.voices:
                    if v is self.main and not v.triggered and v.segue > v.pos:
                        step = min(step, v.out_frames(v.segue))
                    if v.cut_at is not None and v.cut_at > v.pos:
                        step = min(step, v.out_frames(v.cut_at))
                    step = min(step, max(1, v.out_frames(v.end)))
                if self.running:                       # split the block exactly at a hard time
                    hard = self._next_hard(self.now())
                    if hard is not None and 0 < hard * SR < step:
                        step = int(np.ceil(hard * SR))
                step = max(1, step)
                for v in list(self.voices):
                    k = min(step, v.out_frames(v.end))
                    if k > 0:
                        seg = v.read(k)
                        if v.fade_step:
                            g = np.maximum(v.fade - v.fade_step * np.arange(1, k + 1, dtype=np.float32), v.fade_to)
                            v.fade = float(g[-1])
                            if v.fade <= v.fade_to:
                                v.fade_step = 0.0
                            seg *= (g * v.gain)[:, None]
                        else:
                            seg *= v.gain * v.fade
                        out[done:done + k] += seg
                    if v.cut_at is not None and v.pos >= v.cut_at:
                        v.cut_at = None
                        v.fade_out(v.cut_frames / SR)
                    if v.pos >= v.end or (v.fade_to == 0.0 and v.fade_step == 0.0 and v.fade <= 0.001):
                        self._finish(v)
                done += step
                self.frames += step
        return _limit(out)

    # ------------------------------------------------------------ decisions
    def _events(self) -> None:
        now = self.now()
        for _ in range(len(self.requests)):      # only those already asked (handling may queue more)
            what, kw = self.requests.popleft()
            self._handle(what, kw, now)
        if not self.running:
            return
        if self._hour_hole(now):
            return
        if self._hard_due(now):
            return
        m = self.main
        need = m is None or m not in self.voices or (not m.triggered and m.pos >= m.segue)
        if not need or now < self._retry_at:
            return
        if m is not None and m in self.voices and not m.triggered:
            if self.stop_after:
                m.triggered = True
                self.stop_after = False
                self.running = False
                self.stopped_reason = "Stopped after the song, as asked"
                self.event(self.stopped_reason)
                return
            if self.settings().get("mode") == "manual" and not self.waiting:
                m.triggered = True
                self.waiting = True
                return
        if self.waiting:
            return
        self._advance(now)

    def _handle(self, what: str, kw: dict, now: float) -> None:
        if what == "next":
            for v in self.voices:
                v.triggered = True
                v.fade_out(kw.get("fade", 0.6), "skip")
            self.waiting = False
            self.running = True
            self.stopped_reason = None
            self._advance(now, force=True)
        elif what == "play":
            self.running = True
            self.stopped_reason = None
            if self.waiting or self.main is None or self.main not in self.voices or self.main.triggered:
                self.waiting = False
                self._advance(now, force=True)
        elif what == "stop":
            for v in self.voices:
                v.triggered = True
                v.fade_out(kw.get("fade", 1.0), "stop")
            self.running = False
            self.waiting = False
            self.stopped_reason = "Stopped by " + kw.get("by", "the operator")
            self.event(self.stopped_reason)
        elif what == "stop_after":
            self.stop_after = bool(kw.get("on", True))
        elif what == "play_item":
            it = self.logs.get(kw["item_id"])
            if it and it["state"] == "pending":
                for v in self.voices:
                    v.triggered = True
                    v.fade_out(kw.get("fade", 0.6), "skip")
                self.running = True
                self.waiting = False
                self.stopped_reason = None
                self._start_item(it, now)              # the API made it the next item first

    def _refresh_timed(self, now: float) -> None:
        if self._timed_ver == self.logs.version and self._timed:
            return
        self._timed_ver = self.logs.version
        today = self.logs.today(now)
        rows = self.db.q("SELECT id, day, pos, sched, timing FROM items WHERE state = 'pending' AND timing IN "
                         "('soft', 'hard') AND sched IS NOT NULL AND day IN (?, ?, ?)",
                         (self.logs.next_day(today, -1), today, self.logs.next_day(today, 1)))
        self._timed = sorted((self.logs.day_start(r["day"]) + r["sched"], r["id"], r["timing"], r["day"], r["pos"])
                             for r in rows)

    def _next_hard(self, now: float) -> float | None:
        """Seconds until the next hard-timed item or hour mark, if any."""
        self._refresh_timed(now)
        nxt = min((t[0] - now for t in self._timed if t[2] == "hard" and t[0] > now), default=None)
        w = self._window(now)
        if w:
            for mark in (w[0], w[1], w[0] + 3600):
                if mark > now and (nxt is None or mark - now < nxt):
                    nxt = mark - now
        return nxt

    # ------------------------------------------------------------ hour format
    def _hours(self) -> dict | None:
        h = self.settings().get("hours") or {}
        return h if h.get("on") else None

    def _window(self, now: float, h: dict | None = None) -> tuple[float, float] | None:
        """(music starts, music ends) for the clock hour holding `now`, when the hour format is on."""
        h = h or self._hours()
        if not h:
            return None
        import datetime as dt
        t = dt.datetime.fromtimestamp(now, self.logs.tz).replace(minute=0, second=0, microsecond=0)
        top = t.timestamp()
        return top + parse_mmss(h.get("start") or "0:00"), top + parse_mmss(h.get("end") or "60:00")

    def _hour_hole(self, now: float) -> bool:
        """In the gap between the music end mark and the next start mark: fade out, keep quiet."""
        w = self._window(now)
        if not w or w[0] - 0.5 / SR <= now < w[1] - 0.5 / SR:
            if self.idle_reason == "hour":
                self.idle_reason = None
            return False
        if self.idle_reason != "hour":
            self.idle_reason = "hour"
            fade = float((self._hours() or {}).get("fade_s", 0.5))
            for v in self.voices:
                v.triggered = True
                v.fade_out(fade, "hour-end")
            self.event(f"Hour end mark {_clock(now, self.logs.tz)}: quiet until the next start mark")
        nxt_mark = w[0] if now < w[0] else w[0] + 3600
        if 0 < nxt_mark - now < 90 and now >= self._next_hard_check:
            self._next_hard_check = now + 1.0           # have the next hour's first song decoded before its mark
            self._refresh_timed(now)
            soft = [t for t in self._timed if t[2] == "soft" and t[0] <= nxt_mark + 0.5
                    and self._order_after({"day": t[3], "pos": t[4]}, self.pointer)]
            nxt = self.logs.get(max(soft)[1]) if soft else (
                self.logs.next_pending(self.pointer, self.pointer["day"], lookahead_days=1, ensure=False)
                if self.pointer else self._first_today(self.logs.today(nxt_mark)))
            if nxt and nxt.get("song_id"):
                self._want_song(nxt["song_id"])
        return True

    def _hour_rate(self, it: dict, song: dict, now: float) -> float:
        """How fast this song should play so the hour's songs end on the end mark. If even the most
        scaling can't make it, the hour is fixed first: a song that fits is added at the end of the
        hour, or a song is dropped."""
        h = self._hours()
        w = self._window(now, h) if h else None
        if not w or not w[0] - 1 <= now < w[1]:
            return 1.0
        end, left = w[1], w[1] - now
        if left <= 1:
            return 1.0
        m = float(h.get("max_stretch_pct", 4.0)) / 100
        rest, nxt = [], it                       # the songs still to come this hour
        for _ in range(80):
            nxt = self.logs.next_pending(nxt, nxt["day"], lookahead_days=1, ensure=False)
            if not nxt:
                break
            se = self.logs.sched_epoch(nxt)
            if se is not None and se >= end - 1:
                break
            if nxt["type"] == "song" and nxt.get("song_id"):
                s2 = self.library.get(nxt["song_id"])
                if s2 and not s2.get("missing") and s2.get("duration"):
                    rest.append((nxt, s2))

        def need(seq):
            return sum(_play_len(x, last=(i == len(seq) - 1)) for i, x in enumerate(seq))

        def off(n):                              # how far from playing at normal speed, as a log ratio
            return abs(np.log(n / left)) if n > 0 else 99.0

        fill = h.get("fill", True)
        added, short0, sched = [], None, None
        for _ in range(60):
            seq = [song] + [x[1] for x in rest]
            n = need(seq)
            if n - left > 600:                   # way long (a log for another format): leave it
                break
            # Short: add songs, one at a time, while each brings the hour closer to normal speed. With
            # the fill setting on, that's whenever the hour is short, using songs not played today;
            # off, only once the hour is short even at the slowest scaling.
            if n < left - 0.5 and (fill or n < left * (1 - m) - 0.5):
                from .scheduler import Scheduler
                cat = (rest[-1][1] if rest else song).get("category") or it.get("category")
                after = rest[-1][0] if rest else it
                gap = left - n + _overlap(seq[-1])
                if sched is None:
                    sched = Scheduler(self.db, self.logs)
                    day0 = self.logs.day_start(self.logs.today(now))
                    fresh = (day0, day0 + 86400) if fill else None
                    hist = sched._history(now - 3600, now + 3600)
                    taken = {x[1]["id"] for x in rest} | {song["id"]}
                at = now + n - _overlap(seq[-1])
                # A big gap takes ordinary songs; the last one is picked by length to land the hour.
                pick = sched.pick(cat, at, history=hist, exclude=taken, fresh=fresh,
                                  fit=gap if gap < 480 else None) if cat else None
                if not pick or pick["id"] in taken or off(need(seq + [pick])) >= off(n):
                    break
                new = self.logs.insert({"type": "song", "song_id": pick["id"], "title": pick["title"],
                                        "artist": pick["artist"], "category": cat, "ext_id": pick.get("ext_id"),
                                        "sched": after.get("sched"), "data": {"fill": True}}, after_id=after["id"])
                sched._record(hist, pick, at)
                taken.add(pick["id"])
                rest.append((new, self.library.get(pick["id"])))
                short0 = left - n if short0 is None else short0
                added.append(f"{pick['artist']} - {pick['title']}")
            elif n > left * (1 + m) + 0.5 and rest:  # long even at the fastest: drop the song that fits best
                k = min(range(len(rest)), key=lambda i: off(need(seq[:i + 1] + seq[i + 2:])))
                if off(need(seq[:k + 1] + seq[k + 2:])) >= off(n):
                    break
                drop = rest.pop(k)
                self.logs.set_state(drop[0]["id"], "skipped")
                self.event(f"Hour running {n - left:.0f} s long: dropped {drop[1]['artist']} - {drop[1]['title']}")
            else:
                break
        if added:
            self.event(f"Hour running {short0:.0f} s short: added {len(added)} song{'s' if len(added) > 1 else ''} "
                       f"to fill it: " + "; ".join(added))
        n = need([song] + [x[1] for x in rest])
        r = n / left
        rc = min(1 + m, max(1 - m, r))
        if abs(rc - r) > 1e-9:
            self.event(f"This hour's music is {abs(n - left * rc):.0f} s {'long' if r > rc else 'short'} even at "
                       f"{(rc - 1) * 100:+.1f}%", "warn")
        return 1.0 if abs(rc - 1) < 0.0005 else rc

    def _hard_due(self, now: float) -> bool:
        self._refresh_timed(now)
        due = [t for t in self._timed if t[2] == "hard" and now - 30 <= t[0] <= now + 0.5 / SR]
        if not due:
            if now < self._next_hard_check:
                return False
            self._next_hard_check = now + 1.0
            for t in self._timed:                    # decode hard items before they're due
                if t[2] == "hard" and 0 < t[0] - now < 90:
                    it = self.logs.get(t[1])
                    if it and it.get("song_id"):
                        self._want_song(it["song_id"])
            return False
        it = self.logs.get(due[-1][1])
        if not it or it["state"] != "pending":
            self._timed_ver = -1
            return False
        if it.get("song_id") and not isinstance(self.cache.get(it["song_id"]), np.ndarray) \
                and not isinstance(self.cache.get(it["song_id"]), Exception):
            self._want_song(it["song_id"])
            return False                              # wait for it to decode (a few hundred ms)
        fade = float(self.settings().get("hard_fade_s", 2.0))
        for v in self.voices:
            v.triggered = True
            v.fade_out(fade, "hard-time")
        self.waiting = False
        self.event(f"Hard time {_clock(due[-1][0], self.logs.tz)}: {it.get('title') or it['type']}")
        self._start_item(it, now, skip_to=True)
        return True

    def _soft_target(self, now: float, nxt: dict | None) -> dict | None:
        """The latest soft-timed item whose time has passed and that still lies ahead."""
        self._refresh_timed(now)
        cands = [t for t in self._timed if t[2] == "soft" and t[0] <= now
                 and self._order_after({"day": t[3], "pos": t[4]}, self.pointer)]
        if not cands:
            return None
        t = max(cands, key=lambda c: (c[0], c[3], c[4]))
        if nxt and nxt["id"] == t[1]:
            return None
        it = self.logs.get(t[1])
        return it if it and it["state"] == "pending" else None

    def _advance(self, now: float, force: bool = False) -> None:
        for _ in range(60):                    # walk past notes, cues, skipped songs
            today = self.logs.today(now)
            nxt = self.logs.next_pending(self.pointer, today, lookahead_days=1, ensure=False) \
                if self.pointer else self._first_today(today)
            soft = self._soft_target(now, nxt)
            if soft:
                n = self.logs.skip_between(self.pointer, soft)
                self.event(f"Soft time {_clock(self.logs.sched_epoch(soft), self.logs.tz)}: on to "
                           f"{soft.get('title') or soft['type']}" + (f", skipping {n} item(s)" if n else ""))
                nxt = soft
            if not nxt:
                if self.idle_reason != "log":
                    self.idle_reason = "log"
                    self.event("Nothing left in the log to play", "warn")
                if self.main is not None:
                    self.main.triggered = True
                self._retry_at = now + 2.0
                return
            self.idle_reason = None
            w = self._window(now)
            se = self.logs.sched_epoch(nxt) if w else None
            if w and se is not None and w[0] <= now < w[1] - 0.5 and se >= w[1] - 1 and not force:
                if self.idle_reason != "hour-short" and w[1] - now > 3:   # this hour's songs ran out: wait for the mark
                    self.event(f"This hour's songs ran out {w[1] - now:.0f} s before the end mark", "warn")
                self.idle_reason = "hour-short"
                if self.main is not None:
                    self.main.triggered = True
                self._retry_at = now + 0.5
                return
            r = self._start_item(nxt, now)
            if r != "continue":
                return

    def _first_today(self, today: str) -> dict | None:
        return self.logs.next_pending(None, today, lookahead_days=1, ensure=False)

    def _start_item(self, it: dict, now: float, skip_to: bool = False) -> str:
        """Put `it` on air. Returns 'started', 'wait' (not decoded yet) or 'continue' (no audio)."""
        if skip_to and self.pointer and self._order_after(it, self.pointer):
            self.logs.skip_between(self.pointer, it)
        t = it["type"]
        if t in ("note", "cue", "stop"):
            self.logs.set_state(it["id"], "played", aired=now)
            self.pointer = it
            if t == "cue":
                self.event(f"Cue: {it.get('title') or it['data'].get('action') or 'cue'}")
                if self.on_cue:
                    threading.Thread(target=self.on_cue, args=(it,), daemon=True).start()
            if t == "stop":
                self.running = False
                self.stopped_reason = f"Stop in the log{': ' + it['title'] if it.get('title') else ''}"
                self.event(self.stopped_reason)
                if self.main is not None:
                    self.main.triggered = True
                return "stopped"
            return "continue"
        song = self.library.get(it["song_id"]) if it.get("song_id") else None
        if song is None and it.get("category") and (self.settings()["gselector"].get("unmatched") == "fill"):
            from .scheduler import Scheduler
            pick = Scheduler(self.db, self.logs).pick_now(it["category"])
            if pick:
                self.logs.update(it["id"], {"song_id": pick["id"]})
                it = self.logs.get(it["id"])
                song = self.library.get(pick["id"])
                self.event(f"'{it['data'].get('raw', '')[:40] or 'log song'}' isn't in the library; "
                           f"played {song['artist']} - {song['title']} from {it['category']} instead", "warn")
        if song is None or song.get("missing") or not song.get("duration"):
            why = "isn't in the library" if song is None else "is missing from disk" if song.get("missing") \
                else "can't be played"
            self.logs.set_state(it["id"], "skipped")
            self.pointer = it
            self.event(f"Skipped {it.get('artist') or ''} - {it.get('title') or it.get('ext_id') or '?'}: {why}", "warn")
            return "continue"
        data = self.cache.get(song["id"])
        if data is None or (not isinstance(data, (np.ndarray, Exception))):
            self._want_song(song["id"])
            self._retry_at = now + 0.05
            if skip_to:                                   # a hard-timed item: start it the moment it's decoded
                self.requests.append(("play_item", {"item_id": it["id"]}))
            return "wait"
        if isinstance(data, Exception):
            self.logs.set_state(it["id"], "skipped")
            self.pointer = it
            self.event(f"Skipped {song['artist']} - {song['title']}: can't decode ({data})", "warn")
            return "continue"
        s = self.settings()
        gain = 10 ** ((song.get("gain_db") or 0) / 20) if s.get("level_songs", True) else 1.0
        v = Voice(it, song, data, gain, now)        # now = when it reaches air (output buffer included)
        rate = self._hour_rate(it, song, now)
        if rate != 1.0:
            v.set_rate(rate)
        prev = self.main
        if prev is not None and prev in self.voices:
            prev.triggered = True
            rest = prev.end - prev.pos
            max_ov = int(float(s.get("max_overlap_s", 8)) * SR)
            if rest > max_ov and not prev.fade_step:
                prev.cut_at = prev.pos + max_ov
                prev.cut_frames = int(float(s.get("overlap_fade_s", 2.0)) * SR)
        self.voices.append(v)
        self.main = v
        self.pointer = it
        self.waiting = False
        aired = now
        self.logs.set_state(it["id"], "playing", aired=aired)
        v.play_id = self._log_start(it, song, aired)
        self._want_upcoming()
        return "started"

    def _finish(self, v: Voice) -> None:
        if v in self.voices:
            self.voices.remove(v)
        why = v.ended_by or ("complete" if v.pos >= v.end else "segue")
        self.logs.set_state(v.item["id"], "played")
        if v.play_id:
            secs = (v.pos - v.start_frame) / SR / v.rate
            self.db.x("UPDATE plays SET ended = ?, seconds = ?, ended_by = ? WHERE id = ?",
                      (v.started + secs, round(secs, 1), why, v.play_id))
        if v is self.main and not v.triggered:
            pass                                    # the next start happens in _events
        self._release(v.song["id"])

    def _log_start(self, it: dict, song: dict, aired: float) -> int:
        import datetime as dt
        local = dt.datetime.fromtimestamp(aired, self.logs.tz)
        src = self.db.one("SELECT source FROM days WHERE day = ?", (it["day"],))
        length = (song.get("cue_out") or song["duration"]) - (song.get("cue_in") or 0)
        return self.db.x(
            "INSERT INTO plays (started, local_day, local_time, length, song_id, item_id, type, title, artist, album, "
            "label, isrc, composer, year, category, ext_id, path, source) VALUES "
            "(?, ?, ?, ?, ?, ?, 'song', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (aired, local.strftime("%Y-%m-%d"), local.strftime("%H:%M:%S"), round(length, 1), song["id"], it["id"],
             song["title"], song["artist"], song.get("album"), song.get("label"), song.get("isrc"),
             song.get("composer"), song.get("year"), song.get("category"), song.get("ext_id"), song["path"],
             (it["data"] or {}).get("fill") and "fill" or (src or {}).get("source") or "manual"))

    # ------------------------------------------------------------ decoding ahead
    def _want_song(self, song_id: int) -> None:
        if song_id not in self._want:
            self._want.add(song_id)
            if song_id not in self.cache:
                self._prefetch_q.put(song_id)

    def _want_upcoming(self) -> None:
        nxt = self.logs.next_pending(self.pointer, self.pointer["day"] if self.pointer else self.logs.today(),
                                     lookahead_days=1, ensure=False)
        seen = 0
        while nxt and seen < 2:
            if nxt.get("song_id"):
                self._want_song(nxt["song_id"])
                seen += 1
            nxt = self.logs.next_pending(nxt, nxt["day"], lookahead_days=1, ensure=False)

    def _release(self, song_id: int) -> None:
        if any(v.song["id"] == song_id for v in self.voices):
            return
        self._want.discard(song_id)
        self.cache.pop(song_id, None)

    def run_prefetch(self) -> None:
        """Thread: decode songs that will be needed soon."""
        last_ver = -1
        while not self.stop.is_set():
            try:
                sid = self._prefetch_q.get(timeout=0.5)
            except queue.Empty:
                if self.logs.version != last_ver:          # edits change what's next
                    last_ver = self.logs.version
                    with self.lock:
                        keep = {v.song["id"] for v in self.voices}
                        self._want = {s for s in self._want if s in keep}
                        self._want_upcoming()
                        for s in list(self.cache):
                            if s not in self._want and s not in keep:
                                self.cache.pop(s, None)
                continue
            if sid in self.cache or sid not in self._want:
                continue
            self.decode_now(sid)

    def decode_now(self, sid: int) -> None:
        song = self.library.get(sid)
        try:
            if not song:
                raise KeyError("not in the library")
            data = decode_file(self.library.abspath(song["path"]))
        except Exception as e:  # noqa: BLE001
            data = e
            log.warning("can't decode song %s: %s", sid, e)
        with self.lock:
            if sid in self._want:
                self.cache[sid] = data

    # ------------------------------------------------------------ what's on
    def status(self) -> dict:
        with self.lock:
            now = self.now()
            m = self.main if self.main in self.voices else None
            on = None
            if m:
                pos = m.pos / SR
                on = {"item_id": m.item["id"], "song_id": m.song["id"], "title": m.song["title"],
                      "artist": m.song["artist"], "album": m.song.get("album"), "category": m.song.get("category"),
                      "year": m.song.get("year"), "elapsed": round((pos - (m.start_frame / SR)) / m.rate, 1), "rate": round(m.rate, 4),
                      "length": round((m.end - m.start_frame) / SR / m.rate, 1),
                      "segue_in": round(max(0.0, (m.segue - m.pos) / SR / m.rate), 1),
                      "remaining": round(max(0.0, (m.end - m.pos) / SR / m.rate), 1),
                      "intro_left": round(max(0.0, (m.song.get("intro") or 0) - pos) / m.rate, 1),
                      "intro_at": round(max(0.0, (m.song.get("intro") or 0) - m.start_frame / SR) / m.rate, 1)
                      if m.song.get("intro") else None,
                      "segue_at": round((m.segue - m.start_frame) / SR / m.rate, 1),
                      "started": m.started, "fading": bool(m.fade_step)}
            st = {"running": self.running, "waiting": self.waiting, "stop_after": self.stop_after,
                  "mode": self.settings().get("mode", "auto"), "stopped_reason": self.stopped_reason,
                  "idle": self.idle_reason, "on_air": on, "voices": len(self.voices),
                  "underruns": self.underruns, "pointer": self.pointer["id"] if self.pointer else None,
                  "events": list(self.events)[:30], "now": now, "log_version": self.logs.version}
            seg = 0.0 if not m or m.triggered else max(0.0, (m.segue - m.pos) / SR / m.rate)
            st["next_at"] = now + seg
            w = self._window(now) if self.idle_reason == "hour" else None
            if w:                                   # the news hole: when it began and when music resumes
                resumes = w[0] if now < w[0] else w[0] + 3600
                began = w[1] if now >= w[1] else w[1] - 3600
                st["hole"] = {"began": began, "resumes": resumes, "left": round(max(0.0, resumes - now), 1)}
                st["next_at"] = resumes
            return st

    def upcoming(self, n: int = 40) -> list[dict]:
        with self.lock:
            st = self.status()
            ptr = self.pointer
        day = ptr["day"] if ptr else self.logs.today()
        items = self.logs.upcoming(ptr, day, n) if ptr else self.logs.upcoming(None, day, n)
        t = st["next_at"]
        h = self._hours()
        if h:
            return self._hour_etas(items, t, h)
        for it in items:
            sched = self.logs.sched_epoch(it)
            if it["timing"] == "hard" and sched and sched > t:
                t = sched
            it["eta"] = t
            it["offset"] = (t - sched) if sched else None
            t += it["play_s"]
        return items

    def _hour_etas(self, items: list[dict], t: float, h: dict) -> list[dict]:
        """Start times with the hour format: each hour's songs scaled to fill its music window."""
        m = float(h.get("max_stretch_pct", 4.0)) / 100
        groups, cur, wcur = [], [], None
        for it in items:                           # group by the hour each item belongs to
            se = self.logs.sched_epoch(it)
            w = self._window(se, h) if se is not None else (wcur or self._window(t, h))
            if wcur is not None and w != wcur:
                groups.append((wcur, cur))
                cur = []
            wcur = w
            cur.append(it)
        if cur:
            groups.append((wcur, cur))
        for w, grp in groups:
            t = max(t, w[0])                       # each hour's music starts on its start mark
            need = sum(x["play_s"] for x in grp if x["type"] == "song")
            left = w[1] - t
            r = min(1 + m, max(1 - m, need / left)) if need > 0 and left > 1 else 1.0
            for x in grp:
                sched = self.logs.sched_epoch(x)
                x["eta"] = t
                x["offset"] = (t - sched) if sched else None
                x["rate"] = round(r, 4)
                t += x["play_s"] / r
            t = min(t, w[1])                       # and stops at its end mark
        return items


def _overlap(song: dict) -> float:
    """How much of a song's end plays under the next one."""
    return max(0.0, _play_len(song, True) - _play_len(song, False))


def _play_len(song: dict, last: bool) -> float:
    """Seconds a song takes on air: to its segue, or to its end if nothing follows it this hour."""
    start = song.get("cue_in") or 0.0
    stop = (song.get("cue_out") or song["duration"]) if last else (song.get("segue") or song.get("cue_out") or song["duration"])
    return max(0.0, stop - start)


def _clock(epoch: float | None, tz) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(epoch, tz).strftime("%H:%M:%S") if epoch else "?"
