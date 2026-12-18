"""One market's automation: a state machine + mixer that turns the shared
network audio into that market's air signal.

Buses, summed into the market output:
  network  - shared feed; ducked under overlays, muted during breaks
  break    - local spots (from traffic log or clock rotations), then fill
  overlay  - liners and legal IDs, mixed over the (ducked) network, or for legal IDs
             optionally under it (mix.legal_id_mix: under): network stays at full level
             and the ID plays quietly beneath it

Each market either takes the network's local breaks or skips them (an operator switch,
kept in the market's state file): a skipped break leaves the network audio on the air.
"""
from __future__ import annotations

import json
import logging
import os
from collections import deque
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np

from .audio import CH, FAILED, SR, db_to_gain
from .clock import Schedule, TrafficLog, build_clocks, parse_mmss
from .library import Category
from .triggers import Cue

log = logging.getLogger(__name__)


class Ramp:
    """Linear gain ramp: a full 0<->1 swing takes `ms`.
    run() returns a scalar when steady, else an (n,1) gain curve."""

    def __init__(self, value: float, ms: float):
        self.value = float(value)
        self.step = 1.0 / max(ms * SR / 1000.0, 1.0)

    def run(self, target: float, n: int):
        v = self.value
        if v == target or n == 0:
            return v
        direction = 1.0 if target > v else -1.0
        g = v + direction * self.step * np.arange(1, n + 1, dtype=np.float32)
        g = np.minimum(g, target) if direction > 0 else np.maximum(g, target)
        self.value = float(g[-1])
        return g[:, None]


class ClipPlayer:
    """Plays (path, kind) items back to back out of the AudioCache.

    If `refill` is given it is called for the next path whenever the list
    runs out (looping fill / fallback beds); such a player is never done.
    """

    def __init__(self, cache, items, gains: dict, on_event=None, refill=None, max_wait_s: float = 1.5):
        self.cache = cache
        self.items = list(items)
        self.gains = gains
        self.on_event = on_event or (lambda *a: None)
        self.refill = refill
        self.idx = 0
        self.pos = 0
        self._announced = -1
        self._waited = 0
        self.max_wait = int(max_wait_s * SR)
        for p, _ in self.items[:2]:
            cache.request(p)

    @property
    def done(self) -> bool:
        return self.idx >= len(self.items) and self.refill is None

    @property
    def current(self):
        return self.items[self.idx] if self.idx < len(self.items) else None

    def insert_next(self, item) -> None:
        at = self.idx + 1 if self._announced == self.idx else self.idx
        self.items.insert(at, item)
        self.cache.request(item[0])

    def truncate_after_current(self) -> None:
        del self.items[self.idx + 1:]
        self.refill = None

    def read(self, n: int):
        """Return (audio[n,2], frames produced). Fewer frames than n means the
        list ran out (see `done`) or the next file is still being decoded."""
        out = np.zeros((n, CH), np.float32)
        filled = 0
        refills = 0
        while filled < n:
            if self.idx >= len(self.items):
                if self.refill is None or refills >= 3:
                    break
                refills += 1
                nxt = self.refill()
                if not nxt:
                    break
                self.items.append(nxt)
            path, kind = self.items[self.idx]
            clip = self.cache.get(path)
            if clip is None:
                self.cache.request(path)
                self._waited += n - filled
                if self._waited < self.max_wait:
                    break  # still decoding: silence for now, try again next block
                self._skip(path, kind, "not decoded in time")
                continue
            if clip is FAILED:
                self._skip(path, kind, "missing or undecodable")
                continue
            if self._announced != self.idx:
                self._announced = self.idx
                self._waited = 0
                self.on_event("play", kind, path, round(clip.seconds, 2))
                if self.idx + 1 < len(self.items):
                    self.cache.request(self.items[self.idx + 1][0])
            chunk = clip.read(self.pos, n - filled)
            k = len(chunk)
            out[filled:filled + k] = chunk * self.gains.get(kind, 1.0)
            filled += k
            self.pos += k
            if self.pos >= clip.frames:
                self.idx += 1
                self.pos = 0
        return out, filled

    def _skip(self, path, kind, why) -> None:
        log.error("skipping %s %s: %s", kind, path, why)
        self.on_event("skip", kind, path, why)
        self.idx += 1
        self.pos = 0
        self._waited = 0


class Market:
    def __init__(self, cfg: dict, cache, asrun=None, state_dir: str | None = None):
        self.cfg = cfg
        self.id = cfg["id"]
        self.cache = cache
        self.asrun = asrun
        self.state_path = os.path.join(state_dir, f"{self.id}.json") if state_dir else None
        self.last_auto_end: datetime | None = None
        self.last_break_start: datetime | None = None
        # Take the network's local breaks (default), or skip them and stay on the network.
        # An operator switch (Status page / POST /api/breaks), saved in the state file.
        self.take_breaks = True
        self.skipped: dict | None = None  # the break being skipped right now, if any
        self.configure(cfg)

        # live state
        self.in_break = False
        self.rejoin_pending = False
        self.pending_reason = None  # why the break is ending, while its last item plays
        self.break_player: ClipPlayer | None = None
        self.fill_player: ClipPlayer | None = None
        self.break_frames = 0
        self.break_deadline: int | None = None
        self.break_lead_left = 0
        self.break_info: dict = {}
        self.overlay: ClipPlayer | None = None
        self.overlay_delay = 0
        self.overlay_kill = False
        self.overlay_under = False
        self.overlay_queue: deque = deque()
        self.down_frames = 0
        self.fallback_player: ClipPlayer | None = None
        self.last_legal_id: datetime | None = None
        self._failsafe_hour = None
        self.now = datetime.now(timezone.utc)
        self.recent: deque = deque(maxlen=20)
        self._load_state()

    def configure(self, cfg: dict) -> None:
        """(Re)apply settings. Safe to call live between blocks: playing audio, breaks
        in progress and rotation positions are kept."""
        self.cfg = cfg
        self.name = cfg.get("name", self.id)
        self.tz = ZoneInfo(cfg.get("timezone", "UTC"))

        old_cats = getattr(self, "categories", {})
        self.categories: dict[str, Category] = {}
        for name, c in (cfg.get("categories") or {}).items():
            paths = c["path"] if isinstance(c.get("path"), list) else [c["path"]]
            cat = Category(f"{self.id}/{name}", paths, c.get("mode", "sequential"), self.cache)
            if name in old_cats:
                cat.position = old_cats[name].position  # keep rotations where they were
            self.categories[name] = cat

        clocks = build_clocks(cfg.get("clocks"))
        self.schedule = Schedule(clocks, cfg.get("schedule")) if clocks else None
        self.traffic = TrafficLog(cfg["traffic_dir"], cfg.get("traffic_media_dir", cfg["traffic_dir"])) \
            if cfg.get("traffic_dir") else None

        mix = cfg.get("mix", {})
        self.duck = db_to_gain(mix.get("duck_db", -12))
        # Rejoin cuts: "over" = the network comes back ducked and the cut plays over its
        # rejoin audio (default); "clear" = the cut is the break's last item, network still muted.
        self.rejoin_mode = str(mix.get("rejoin_mix") or "over").lower()
        self.rejoin_duck = db_to_gain(mix.get("rejoin_duck_db", mix.get("duck_db", -12)))
        self.duck_lead = int(mix.get("duck_lead_ms", 150) * SR / 1000)
        self.break_lead = int(mix.get("fade_ms", 60) * SR / 1000)
        self.net_gain_db = db_to_gain(mix.get("network_db", 0))
        self.gains = {
            "liner": db_to_gain(mix.get("liner_db", 0)),
            "legal_id": db_to_gain(mix.get("legal_id_db", 0)),
            "spot": db_to_gain(mix.get("spot_db", 0)),
            "fill": db_to_gain(mix.get("fill_db", -6)),
            "fallback": db_to_gain(mix.get("fallback_db", 0)),
            "rejoin": db_to_gain(mix.get("rejoin_db", 0)),
        }
        self.end_policy = mix.get("break_end_policy", "cut")
        self.toggle_holdoff_s = float(mix.get("toggle_holdoff_s", 60))
        self.default_break_s = float(mix["default_break_s"]) if mix.get("default_break_s") else None
        self.rejoin_after_spots = bool(mix.get("rejoin_after_spots", False))
        self.expect_rejoin = bool(cfg.get("expect_rejoin", True))  # set by the engine from the trigger map
        # The feed has its own legal ID trigger (set by the engine): IDs then play only from it,
        # not also from the clock's legal_id on a break.
        self.expect_legal_id = bool(cfg.get("expect_legal_id", False))
        self.max_break = int(float(mix.get("max_break_s", 360)) * SR)
        self.overlay_queue_max = int(mix.get("overlay_queue", 2))
        # "over" (default): duck the network and play on top. "under": leave the network
        # at full level and play the clip beneath it at <kind>_under_db.
        self.overlay_mix = {k: str(mix.get(f"{k}_mix") or "over").lower() for k in ("liner", "legal_id")}
        self.under_gain = {k: db_to_gain(mix.get(f"{k}_under_db", -12)) for k in ("liner", "legal_id")}
        self.liner_category = mix.get("liner_category", "liners")
        self.id_category = mix.get("legal_id_category", "legal_ids")
        self.fill_category = mix.get("fill_category", "fill")
        self.rejoin_category = mix.get("rejoin_category", "rejoin")

        self.fade_ms = mix.get("fade_ms", 60)
        prev = {k: getattr(self, k).value for k in ("net_ramp", "bus_ramp", "ov_ramp") if hasattr(self, k)}
        self.net_ramp = Ramp(prev.get("net_ramp", 1.0), mix.get("duck_ms", 250))
        self.bus_ramp = Ramp(prev.get("bus_ramp", 0.0), self.fade_ms)
        self.ov_ramp = Ramp(prev.get("ov_ramp", 1.0), self.fade_ms)

        fb = cfg.get("fallback") or {}
        self.fallback_category = fb.get("category", "fallback")
        self.fallback_after = int(float(fb.get("after_s", 10)) * SR)

        lf = cfg.get("legal_id_failsafe") or {}
        self.failsafe = bool(lf.get("enabled", True))
        self.failsafe_deadline = parse_mmss(lf.get("deadline", "02:00"))
        self.failsafe_window = parse_mmss(lf.get("window_before", "05:00"))


    # ------------------------------------------------------------ helpers
    def local(self, now_utc: datetime | None = None) -> datetime:
        return (now_utc or self.now).astimezone(self.tz)

    def _take(self, category: str, count: int = 1) -> list[str]:
        cat = self.categories.get(category)
        if not cat:
            log.warning("[%s] no category %r configured", self.id, category)
            return []
        items = cat.take(count)
        if len(items) < count:
            log.warning("[%s] category %r has no audio", self.id, category)
        return items

    def _event(self, event: str, kind: str = "", path: str = "", detail="") -> None:
        rec = {"time": self.local().isoformat(timespec="seconds"), "event": event, "kind": kind,
               "file": os.path.basename(path) if path else "", "detail": detail}
        self.recent.append(rec)
        if self.asrun:
            self.asrun.log(self.id, self.local(), event, kind, path, detail)

    def _player_event(self, event, kind, path, detail) -> None:
        self._event(event.upper(), kind, path, detail)

    def _refill_from(self, category: str, kind: str):
        def refill():
            items = self._take(category, 1)
            return (items[0], kind) if items else None
        return refill

    # ------------------------------------------------------------ cues
    def cue(self, cue: Cue, now_utc: datetime | None = None) -> None:
        if now_utc:
            self.now = now_utc
        local = self.local()
        a = cue.action
        if a in ("breaks_take", "breaks_skip"):
            self.set_take_breaks(a == "breaks_take", cue.raw)
            return
        if not self.take_breaks and not self.in_break and a in ("break_start", "break_end", "break_toggle"):
            self._skip_cue(a, cue, local)
            return
        if a == "break_toggle":
            # One pulsed relay marks both ends of the break. If the break already ended on its own
            # (duration / max timeout) moments ago, this pulse is that break's late end: ignore it
            # instead of starting a new break out of phase with the network.
            if self.in_break and not self.rejoin_pending:
                self.end_break("toggle")
            elif self.last_auto_end is not None and (
                    (local - self.last_auto_end).total_seconds() < self.toggle_holdoff_s or
                    (self.last_break_start is not None and
                     (local - self.last_break_start).total_seconds() < self.max_break / SR)):
                self._event("IGNORED", "break", detail="toggle pulse right after a timed-out break: treated as its end")
                self.last_auto_end = None
            else:
                self._start_break(cue, local)
        elif a == "break_start":
            self._start_break(cue, local)
        elif a == "break_end":
            self.end_break("cue")
        elif a == "liner":
            if self.in_break:
                self._event("IGNORED", "liner", detail="liner cue during break")
                return
            cat = f"{self.liner_category}_{cue.category}" if cue.category and \
                f"{self.liner_category}_{cue.category}" in self.categories else self.liner_category
            items = self._take(cat, 1)
            if not items:
                return
            if len(self.overlay_queue) >= self.overlay_queue_max:
                self._event("DROPPED", "liner", items[0], "overlay queue full")
                return
            self.overlay_queue.append((items[0], "liner"))
        elif a == "legal_id":
            items = self._take(self.id_category, 1)
            if not items:
                self._event("MISSING", "legal_id", detail="no legal ID audio configured!")
                return
            self.last_legal_id = local
            if self.in_break and not self.rejoin_pending:
                if self.break_player and not self.break_player.done:
                    self.break_player.insert_next((items[0], "legal_id"))
                else:
                    self.break_player = ClipPlayer(self.cache, [(items[0], "legal_id")], self.gains,
                                                   self._player_event)
                    self.fill_player = None
            else:
                self.overlay_queue.appendleft((items[0], "legal_id"))
                while len(self.overlay_queue) > self.overlay_queue_max:
                    self.overlay_queue.pop()

    # ------------------------------------------------------------ take / skip breaks
    def set_take_breaks(self, take: bool, by: str = "") -> None:
        if take == self.take_breaks:
            return
        self.take_breaks = take
        self._event("BREAKS_TAKE" if take else "BREAKS_SKIP", "break",
                    detail=("taking local breaks" if take else "skipping local breaks: staying on the network")
                    + (f" ({by})" if by else ""))
        if not take and self.in_break and not self.rejoin_pending:
            self.end_break("breaks switched to skip")
        if take:
            self.skipped = None
        self.save_state()

    def _skip_cue(self, a: str, cue: Cue, local: datetime) -> None:
        """Breaks are switched off: the network stays on the air. Spots aren't taken from their
        rotations, but the break's legal ID (from the clock) and the rejoin cut still play, over
        the network: the ID where the clock puts it (start of the break, or at the rejoin) and the
        rejoin cut when the network rejoins (or when a feed without rejoins reaches the break's length)."""
        sk = self.skipped
        active = sk is not None and (local - sk["at"]).total_seconds() < self.max_break / SR
        if a == "break_end" or (a == "break_toggle" and active):
            if active:
                self._skip_end(f"network rejoin ({cue.source})")
            self.skipped = None
            return
        if active and a == "break_start":
            return  # repeated start for the break already being skipped
        match = self.schedule.match(local, cue.break_id) if self.schedule else None
        slot = match[0] if match else None
        lid_at = slot.legal_id if slot and slot.legal_id and not self.expect_legal_id else None
        if lid_at and lid_at != "end":
            self._queue_overlay(self.id_category, "legal_id", local)
        # Same length rules as a taken break, so a feed that sends no rejoin still gets its rejoin cut.
        length = cue.duration
        if length is None and not self.expect_rejoin:
            length = (float(slot.max_duration_s) if slot and slot.max_duration_s else None) or self.default_break_s
        self.skipped = {"at": local, "slot": slot.name if slot else None, "break_id": cue.break_id,
                        "id_at_end": lid_at == "end", "length_s": length}
        self._event("BREAK_SKIPPED", "break", detail=json.dumps(
            {"slot": self.skipped["slot"], "break_id": cue.break_id, "source": cue.source,
             "legal_id": lid_at and ("at the rejoin" if lid_at == "end" else "played"),
             "length_s": length}))

    def _queue_overlay(self, category: str, kind: str, local: datetime | None = None) -> bool:
        """Put one clip from `category` at the front of the overlay queue (over the network)."""
        if kind == "rejoin":
            path = self._rejoin_cut()
            items = [path] if path else []
        else:
            items = self._take(category, 1)
        if not items:
            return False
        if kind == "legal_id":
            self.last_legal_id = local or self.local()
        self.overlay_queue.appendleft((items[0], kind))
        self.cache.request(items[0])
        while len(self.overlay_queue) > self.overlay_queue_max:
            self.overlay_queue.pop()
        return True

    def _skip_end(self, reason: str) -> None:
        """The network's break is over: play the end-of-break legal ID (if the clock has one there),
        then the rejoin cut, over the network, as a taken break would."""
        sk = self.skipped
        if not sk:
            return
        played = []
        if self._queue_overlay(self.rejoin_category, "rejoin"):
            played.append("rejoin cut")
        if sk.get("id_at_end") and self._queue_overlay(self.id_category, "legal_id"):
            played.insert(0, "legal ID")  # queued in front of the rejoin cut
        self._event("SKIPPED_END", "break", detail=f"{reason} after "
                    f"{(self.local() - sk['at']).total_seconds():.0f}s on the network"
                    + (f"; playing {' then '.join(played)}" if played else ""))
        self.skipped = None

    def _start_break(self, cue: Cue, local: datetime) -> None:
        if self.in_break:
            self._event("IGNORED", "break", detail="break_start while already in break")
            return
        items: list[tuple[str, str]] = []
        slot_name, source = None, "none"
        # Break length, for feeds that never send a rejoin: the cue itself (relay / metadata dur=)
        # beats the clock slot's duration_s, which beats this feed's default_break_s.
        limit_s = cue.duration
        length_from = "cue" if limit_s else None
        match = self.schedule.match(local, cue.break_id) if self.schedule else None
        if match:
            slot, slot_time = match
            slot_name = slot.name
            paths = self.traffic.items_for(slot_time, slot.name) if self.traffic else None
            if paths is not None:
                source = "traffic"
            else:
                source = "clock"
                paths = [p for cat, cnt in slot.items for p in self._take(cat, cnt)]
            items = [(p, "spot") for p in paths]
            if slot.legal_id and not self.expect_legal_id:
                lid = self._take(self.id_category, 1)
                if lid:
                    self.last_legal_id = local
                    if slot.legal_id == "end":
                        items.append((lid[0], "legal_id"))
                    else:
                        items.insert(0, (lid[0], "legal_id"))
            if limit_s is None and slot.max_duration_s and not self.expect_rejoin:
                limit_s = float(slot.max_duration_s)
                length_from = "clock"
        # A feed that sends rejoins ends its own breaks: the clock's duration_s and default_break_s
        # don't cut them short (max_break_s still guards against a lost rejoin).
        if limit_s is None and self.default_break_s and not self.expect_rejoin:
            limit_s = self.default_break_s
            length_from = "default"
        if limit_s is None and not self.expect_rejoin:
            log.warning("[%s] break has no known length and this feed sends no rejoin: it will run to "
                        "max_break_s (%ds). Set duration_s on the clock slot or default_break_s.",
                        self.id, self.max_break // SR)
            length_from = "max_break_s"
        self.in_break = True
        self.last_break_start = local
        self.rejoin_pending = False
        self.break_frames = 0
        self.break_deadline = int(limit_s * SR) if limit_s else None
        self.break_lead_left = self.break_lead
        self.bus_ramp.value = 1.0
        self.break_player = ClipPlayer(self.cache, items, self.gains, self._player_event)
        self.fill_player = None
        self.overlay_queue.clear()
        if self.overlay:
            self.overlay_kill = True
        self.break_info = {"slot": slot_name, "source": source, "break_id": cue.break_id,
                           "duration_s": limit_s, "length_from": length_from or "rejoin cue",
                           "legal_id": "own trigger" if match and match[0].legal_id and self.expect_legal_id
                           else (match[0].legal_id if match else None),
                           "items": [os.path.basename(p) for p, _ in items]}
        self._event("BREAK_START", "break", detail=json.dumps(self.break_info))

    def _rejoin_cut(self) -> str | None:
        """One cut from the rejoin category, or None if it has no audio (then no cut plays)."""
        cat = self.categories.get(self.rejoin_category)
        if not cat or not cat.files:
            return None
        items = cat.take(1)
        return items[0] if items else None

    def end_break(self, reason: str) -> None:
        if not self.in_break or self.rejoin_pending:
            return
        bp = self.break_player
        finish = self.end_policy == "finish" and reason != "max_break_s" and bp and not bp.done
        cut = self._rejoin_cut() if self.rejoin_mode == "clear" else None  # "over": picked at the rejoin
        if not finish and not cut:
            self._rejoin(reason)
            return
        self.rejoin_pending = True
        self.pending_reason = reason
        if finish:
            bp.truncate_after_current()  # let the current spot end
            if cut:
                bp.items.append((cut, "rejoin"))
                self.cache.request(cut)
        else:  # cut the break now and play the rejoin cut in the clear
            self.break_player = ClipPlayer(self.cache, [(cut, "rejoin")], self.gains, self._player_event)
            self.break_lead_left = 0
        self.fill_player = None
        what = ("finishing current item" if finish else "") + (" then " if finish and cut else "") + \
            (f"rejoin cut {os.path.basename(cut)}" if cut else "")
        self._event("BREAK_END_PENDING", "break", detail=f"{reason}: {what}")

    def _rejoin(self, reason: str) -> None:
        self.last_auto_end = self.local() if reason in ("duration", "max_break_s") else None
        self.in_break = False
        self.rejoin_pending = False
        self.pending_reason = None
        self._event("BREAK_END", "break", detail=f"{reason} after {self.break_frames / SR:.1f}s")
        if self.rejoin_mode != "clear":
            cut = self._rejoin_cut()
            if cut:  # plays over the network's own rejoin audio, which comes back ducked under it
                self.overlay_queue.appendleft((cut, "rejoin"))
                self.cache.request(cut)

    # ------------------------------------------------------------ audio
    def render(self, net: np.ndarray, net_ok: bool) -> np.ndarray:
        n = len(net)

        # Source supervision: after N seconds of no network audio, play the fallback bed.
        if net_ok:
            if self.fallback_player:
                self._event("NETWORK_RESTORED")
                self.fallback_player = None
            self.down_frames = 0
        else:
            self.down_frames += n
            if self.down_frames >= self.fallback_after and self.fallback_category in self.categories:
                if not self.fallback_player:
                    self._event("FALLBACK", detail="network feed lost")
                    self.fallback_player = ClipPlayer(self.cache, [], self.gains, self._player_event,
                                                      refill=self._refill_from(self.fallback_category, "fallback"))
                net, _ = self.fallback_player.read(n)

        # Break timers.
        if self.in_break:
            self.break_frames += n
            if self.break_frames >= self.max_break and not self.rejoin_pending:
                self._event("BREAK_TIMEOUT", "break", detail="no break end received; forcing rejoin")
                self.end_break("max_break_s")
            elif self.rejoin_pending and (self.break_player is None or self.break_player.done):
                self._rejoin(self.pending_reason or "finished")
            elif self.rejoin_pending and self.break_frames >= self.max_break + 120 * SR:
                self._rejoin("max_break_s")  # last resort: a stuck rejoin cut can't hold the break
            elif self.rejoin_after_spots and not self.rejoin_pending and self.break_player is not None \
                    and self.break_player.items and self.break_player.done:
                self.end_break("spots finished")
            elif self.break_deadline is not None and self.break_frames >= self.break_deadline:
                self.end_break("duration")

        # Start the next queued overlay (never during a break).
        if self.overlay is None and self.overlay_queue and not self.in_break:
            path, kind = self.overlay_queue.popleft()
            under = self.overlay_mix.get(kind) == "under"
            gains = {**self.gains, kind: self.under_gain[kind]} if under else self.gains
            self.overlay = ClipPlayer(self.cache, [(path, kind)], gains, self._player_event)
            self.overlay_under = under
            # Nothing to duck first when the ID plays under, or when the network is only now
            # coming back from a break (it fades straight in at the ducked level).
            self.overlay_delay = 0 if under or kind == "rejoin" else self.duck_lead
            self.overlay_duck = self.rejoin_duck if kind == "rejoin" else self.duck
            self.overlay_kill = False
            self.ov_ramp.value = 1.0

        # Network bus.
        ducking = self.overlay is not None and not self.overlay_kill and not getattr(self, "overlay_under", False)
        net_target = 0.0 if self.in_break else (getattr(self, "overlay_duck", self.duck) if ducking else 1.0)
        out = net * (self.net_ramp.run(net_target, n) * self.net_gain_db)

        # Break bus.
        if self.break_player or self.fill_player:
            g = self.bus_ramp.run(1.0 if self.in_break else 0.0, n)
            out = out + self._break_audio(n) * g
            if not self.in_break and self.bus_ramp.value <= 0.0:
                self.break_player = None
                self.fill_player = None

        # Overlay bus.
        if self.overlay:
            ov = np.zeros((n, CH), np.float32)
            start = min(self.overlay_delay, n)
            self.overlay_delay -= start
            if start < n:
                chunk, _ = self.overlay.read(n - start)
                ov[start:] = chunk
            g = self.ov_ramp.run(0.0 if self.overlay_kill else 1.0, n)
            out = out + ov * g
            if self.overlay.done or (self.overlay_kill and self.ov_ramp.value <= 0.0):
                self.overlay = None
                self.overlay_kill = False

        return np.clip(out, -1.0, 1.0, out=out)

    def _break_audio(self, n: int) -> np.ndarray:
        out = np.zeros((n, CH), np.float32)
        pos = min(self.break_lead_left, n)  # let the network fade out before spot 1
        self.break_lead_left -= pos
        bp = self.break_player
        if pos < n and bp and not bp.done:
            chunk, got = bp.read(n - pos)
            out[pos:] = chunk
            if not bp.done:
                return out
            pos += got
        if pos < n and self.in_break and not self.rejoin_pending and self.fill_category in self.categories:
            if not self.fill_player:
                self.fill_player = ClipPlayer(self.cache, [], self.gains, self._player_event,
                                              refill=self._refill_from(self.fill_category, "fill"))
            chunk, _ = self.fill_player.read(n - pos)
            out[pos:] = chunk
        return out

    # ------------------------------------------------------------ housekeeping
    def tick(self, now_utc: datetime) -> None:
        """Called ~once a second: legal ID failsafe."""
        self.now = now_utc
        if self.skipped:
            gone = (self.local() - self.skipped["at"]).total_seconds()
            if self.skipped.get("length_s") and gone >= self.skipped["length_s"]:
                self._skip_end("break length reached")
            elif gone >= self.max_break / SR:
                self._skip_end("no rejoin received (max_break_s)")
        if not self.failsafe:
            return
        local = self.local()
        top = local.replace(minute=0, second=0, microsecond=0)
        into = (local - top).total_seconds()
        if self.failsafe_deadline <= into < self.failsafe_deadline + 120 and self._failsafe_hour != top:
            self._failsafe_hour = top
            window_start = top - timedelta(seconds=self.failsafe_window)
            if self.last_legal_id is None or self.last_legal_id < window_start:
                self._event("FAILSAFE", "legal_id", detail="no legal ID near top of hour; forcing one")
                self.cue(Cue("legal_id", source="failsafe"))

    def prefetch(self, now_utc: datetime, lookahead_s: float = 180) -> None:
        """Ask the decoder to warm up everything we may need soon."""
        for cat in self.categories.values():
            for p in cat.peek(2):
                self.cache.request(p)
        if not self.schedule:
            return
        local = self.local(now_utc)
        for slot, slot_time in self.schedule.upcoming(local, lookahead_s):
            paths = self.traffic.items_for(slot_time, slot.name) if self.traffic else None
            if paths is None:
                skip: dict[str, int] = {}
                paths = []
                for cat, cnt in slot.items:
                    c = self.categories.get(cat)
                    if c:
                        paths += c.peek(cnt, skip.get(cat, 0))
                        skip[cat] = skip.get(cat, 0) + cnt
            for p in paths:
                self.cache.request(p)

    def rescan(self) -> None:
        for cat in self.categories.values():
            cat.rescan()

    def _load_state(self) -> None:
        if not self.state_path or not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, encoding="utf-8") as f:
                st = json.load(f)
            for name, pos in st.get("positions", {}).items():
                if name in self.categories:
                    self.categories[name].position = int(pos)
            if st.get("last_legal_id"):
                self.last_legal_id = datetime.fromisoformat(st["last_legal_id"])
            if "take_breaks" in st:
                self.take_breaks = bool(st["take_breaks"])
        except Exception as e:  # noqa: BLE001
            log.warning("[%s] could not load state: %s", self.id, e)

    def save_state(self) -> None:
        if not self.state_path:
            return
        st = {"positions": {k: c.position for k, c in self.categories.items()},
              "last_legal_id": self.last_legal_id.isoformat() if self.last_legal_id else None,
              "take_breaks": self.take_breaks}
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(tmp, self.state_path)

    def now_playing(self, song: dict | None, song_start: float = 0.0) -> dict:
        """JSON for the HLS #EXTINF title, same shape as the Audacy reference streams."""
        if self.in_break or self.fallback_player or not song:
            cur = {"type": "UNSPECIFIED", "title": self.name, "album": "", "artist": self.name,
                   "image": "", "duration": 0, "start": round(self.now.timestamp(), 3), "id": "", "category": ""}
        else:
            title = song.get("StreamTitle", "")
            artist, sep, track = title.partition(" - ")
            if not sep:
                artist, track = "", title
            cur = {"type": "SONG", "title": track.strip(), "album": "", "artist": artist.strip(), "image": "",
                   "duration": 0, "start": round(song_start, 3), "id": "", "category": ""}
        return {"current": cur, "upcoming": []}

    def _next_breaks(self, count: int = 3) -> list[dict]:
        if not self.schedule:
            return []
        local = self.local()
        ups = sorted(self.schedule.upcoming(local, 7200), key=lambda st: st[1])[:count]
        return [{"slot": s.name, "at": t.strftime("%H:%M:%S"), "length_s": s.max_duration_s,
                 "in_s": int((t - local).total_seconds())} for s, t in ups]

    def slots_without_length(self) -> list[str]:
        if self.default_break_s or not self.schedule:
            return []
        return sorted({f"{c.name}/{s.name}" for c in self.schedule.clocks.values()
                       for s in c.slots if not s.max_duration_s})

    def status(self) -> dict:
        mode = "break" if self.in_break else ("fallback" if self.fallback_player else "network")
        cur = None
        if self.in_break:
            p = self.break_player.current if self.break_player and not self.break_player.done else None
            cur = p or (("fill", "fill") if self.fill_player else None)
        ov = self.overlay.current if self.overlay else None
        return {
            "id": self.id, "name": self.name, "mode": mode,
            "local_time": self.local().isoformat(timespec="seconds"),
            "break": dict(self.break_info, elapsed_s=round(self.break_frames / SR, 1)) if self.in_break else None,
            "break_playing": os.path.basename(cur[0]) if cur else None,
            "take_breaks": self.take_breaks,
            "skipped_break": {"slot": self.skipped["slot"], "break_id": self.skipped["break_id"],
                              "elapsed_s": round((self.local() - self.skipped["at"]).total_seconds())}
            if self.skipped else None,
            "overlay": os.path.basename(ov[0]) if ov else None,
            "overlay_queue": len(self.overlay_queue),
            "last_legal_id": self.last_legal_id.isoformat(timespec="seconds") if self.last_legal_id else None,
            "categories": {k: len(c.files) for k, c in self.categories.items()},
            "next_breaks": self._next_breaks(),
            "recent": list(self.recent)[-8:],
        }
