"""Day logs: the ordered list of what will play, and live edits to it.

Each station day (midnight to midnight, station time) has its own log. Items are
songs (music or imaging), notes, stops (automation halts until someone presses
Play) and cues (an action fired as the item comes up). An item can carry a timing:

  soft  once its scheduled time has passed, the current song finishes and this one
        plays next; items still waiting before it are skipped
  hard  at its scheduled time, whatever is playing fades and this one starts

Edits are allowed on anything not yet aired. Positions are renumbered per day.
"""
from __future__ import annotations

import datetime as dt
import json
import threading
import time

TYPES = ("song", "note", "stop", "cue")
TIMINGS = ("", "soft", "hard")


def item_length(it: dict) -> float:
    """Seconds an item takes before the next starts (segue - cue in), or its stated length."""
    if it.get("type") != "song":
        return 0.0
    if it.get("duration"):
        start = it.get("cue_in") or 0.0
        seg = it.get("segue") or it.get("cue_out") or it["duration"]
        return max(0.0, seg - start)
    return float(it.get("length") or 0)


class LogStore:
    def __init__(self, db, tz):
        self.db = db
        self.tz = tz
        self.version = 0                 # bumps on every change, so pages know to refresh
        self.lock = threading.RLock()
        self.ensure_day = None           # set by the station: makes a day's log on demand

    def _bump(self):
        self.version += 1

    # ------------------------------------------------------------ time
    def today(self, now: float | None = None) -> str:
        return dt.datetime.fromtimestamp(now or time.time(), self.tz).strftime("%Y-%m-%d")

    def day_start(self, day: str) -> float:
        d = dt.date.fromisoformat(day)
        return dt.datetime(d.year, d.month, d.day, tzinfo=self.tz).timestamp()

    def sched_epoch(self, it: dict) -> float | None:
        return None if it.get("sched") is None else self.day_start(it["day"]) + it["sched"]

    @staticmethod
    def next_day(day: str, n: int = 1) -> str:
        return (dt.date.fromisoformat(day) + dt.timedelta(days=n)).isoformat()

    # ------------------------------------------------------------ reading
    def items(self, day: str) -> list[dict]:
        rows = self.db.q(
            "SELECT i.*, s.duration, s.cue_in, s.intro, s.segue, s.cue_out, s.path, s.album, s.missing, "
            "s.enabled AS song_enabled, s.year FROM items i LEFT JOIN songs s ON s.id = i.song_id "
            "WHERE i.day = ? ORDER BY i.pos", (day,))
        for r in rows:
            r["data"] = json.loads(r["data"]) if r.get("data") else {}
            r["play_s"] = item_length(r)
        return rows

    def get(self, item_id: int) -> dict | None:
        r = self.db.one(
            "SELECT i.*, s.duration, s.cue_in, s.intro, s.segue, s.cue_out, s.path, s.album, s.missing, "
            "s.enabled AS song_enabled FROM items i LEFT JOIN songs s ON s.id = i.song_id WHERE i.id = ?",
            (item_id,))
        if r:
            r["data"] = json.loads(r["data"]) if r.get("data") else {}
            r["play_s"] = item_length(r)
        return r

    def days(self, start: str | None = None, n: int = 14) -> list[dict]:
        start = start or self.next_day(self.today(), -2)
        out = []
        for i in range(n):
            day = self.next_day(start, i)
            info = self.db.one("SELECT * FROM days WHERE day = ?", (day,)) or {"day": day, "source": None}
            c = self.db.one("SELECT COUNT(*) AS items, SUM(type='song') AS songs, SUM(state='played') AS played, "
                            "SUM(state='pending') AS pending FROM items WHERE day = ?", (day,))
            out.append({**info, **{k: v or 0 for k, v in c.items()}})
        return out

    def has_day(self, day: str) -> bool:
        return bool(self.db.one("SELECT 1 FROM days WHERE day = ?", (day,)))

    def next_pending(self, after: dict | None, day: str | None = None, lookahead_days: int = 2,
                     ensure: bool = True) -> dict | None:
        """The next item waiting to air after `after` (or from the start of `day`)."""
        if after:
            day, pos = after["day"], after["pos"]
        else:
            pos = -1
        for i in range(lookahead_days + 1):
            d = self.next_day(day, i)
            if ensure and not self.has_day(d) and self.ensure_day:
                self.ensure_day(d)
            r = self.db.one("SELECT id FROM items WHERE day = ? AND pos > ? AND state = 'pending' "
                            "ORDER BY pos LIMIT 1", (d, pos if i == 0 else -1))
            if r:
                return self.get(r["id"])
        return None

    def upcoming(self, after: dict | None, day: str, n: int = 50) -> list[dict]:
        out, cur = [], after
        d = day
        while len(out) < n:
            nxt = self.next_pending(cur, d, lookahead_days=1)
            if not nxt:
                break
            out.append(nxt)
            cur, d = nxt, nxt["day"]
        return out

    # ------------------------------------------------------------ writing a whole day
    def replace_day(self, day: str, items: list[dict], source: str, by: str = "",
                    source_file: str | None = None, source_mtime: float | None = None,
                    now: float | None = None) -> dict:
        """Load a new log for `day`. Aired items stay; waiting ones are replaced. For today,
        items scheduled more than 5 minutes ago are dropped (their time has passed)."""
        now = now or time.time()
        cutoff = None
        if day == self.today(now):
            cutoff = now - self.day_start(day) - 300
        with self.lock, self.db.tx() as db:
            db.con.execute("DELETE FROM items WHERE day = ? AND state = 'pending'", (day,))
            base = db.con.execute("SELECT COALESCE(MAX(pos), -1) FROM items WHERE day = ?", (day,)).fetchone()[0] + 1
            kept = 0
            for it in items:
                if cutoff is not None and it.get("sched") is not None and it["sched"] < cutoff:
                    continue
                self._insert(db, day, base + kept, it)
                kept += 1
            db.con.execute("INSERT OR REPLACE INTO days (day, source, source_file, source_mtime, created, created_by) "
                           "VALUES (?, ?, ?, ?, ?, ?)", (day, source, source_file, source_mtime, now, by))
        self._bump()
        return {"day": day, "items": kept, "dropped": len(items) - kept}

    def _insert(self, db, day: str, pos: int, it: dict) -> int:
        typ = it.get("type", "song")
        if typ not in TYPES:
            raise ValueError(f"item type must be one of {TYPES}")
        timing = it.get("timing") or ""
        if timing not in TIMINGS:
            raise ValueError("timing must be '', soft or hard")
        data = it.get("data") or {}
        cur = db.con.execute(
            "INSERT INTO items (day, pos, type, song_id, category, title, artist, ext_id, sched, timing, length, "
            "state, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
            (day, pos, typ, it.get("song_id"), it.get("category"), it.get("title"), it.get("artist"),
             it.get("ext_id"), it.get("sched"), timing, it.get("length"), json.dumps(data) if data else None))
        return cur.lastrowid

    def mark_day(self, day: str, source: str, by: str = "") -> None:
        self.db.x("INSERT OR IGNORE INTO days (day, source, created, created_by) VALUES (?, ?, ?, ?)",
                  (day, source, time.time(), by))

    # ------------------------------------------------------------ live edits
    def _renumber(self, db, day: str, ids: list[int]) -> None:
        for i, iid in enumerate(ids):
            db.con.execute("UPDATE items SET pos = ? WHERE id = ?", (i, iid))

    def _order(self, db, day: str) -> list[int]:
        return [r[0] for r in db.con.execute("SELECT id FROM items WHERE day = ? ORDER BY pos", (day,))]

    def _editable(self, item_id: int) -> dict:
        it = self.get(item_id)
        if not it:
            raise KeyError("that log item no longer exists")
        if it["state"] != "pending":
            raise ValueError(f"'{it.get('title') or it['type']}' has already {it['state']}; only waiting items can change")
        return it

    def insert(self, spec: dict, after_id: int | None = None, day: str | None = None) -> dict:
        """Insert after an item (or at the start of `day`). Returns the new item."""
        with self.lock, self.db.tx() as db:
            if after_id:
                ref = db.con.execute("SELECT day, pos FROM items WHERE id = ?", (after_id,)).fetchone()
                if not ref:
                    raise KeyError("that log item no longer exists")
                day, at = ref[0], ref[1] + 1
            else:
                day = day or self.today()
                at = 0
            if not db.con.execute("SELECT 1 FROM days WHERE day = ?", (day,)).fetchone():
                db.con.execute("INSERT INTO days (day, source, created) VALUES (?, 'manual', ?)", (day, time.time()))
            order = self._order(db, day)
            new = self._insert(db, day, 10 ** 6, spec)
            order.insert(min(at, len(order)), new)
            self._renumber(db, day, order)
        self._bump()
        return self.get(new)

    def move(self, item_id: int, after_id: int | None, day: str | None = None) -> dict:
        """Move a waiting item to just after another (or to the start of `day`); can cross days."""
        it = self._editable(item_id)
        with self.lock, self.db.tx() as db:
            if after_id:
                if after_id == item_id:
                    return it
                ref = db.con.execute("SELECT day, pos FROM items WHERE id = ?", (after_id,)).fetchone()
                if not ref:
                    raise KeyError("the item to move after no longer exists")
                to_day = ref[0]
            else:
                to_day = day or it["day"]
            src = [i for i in self._order(db, it["day"]) if i != item_id]
            if to_day != it["day"]:
                self._renumber(db, it["day"], src)
                dst = self._order(db, to_day)
                db.con.execute("UPDATE items SET day = ? WHERE id = ?", (to_day, item_id))
            else:
                dst = src
            dst.insert(dst.index(after_id) + 1 if after_id else 0, item_id)
            self._renumber(db, to_day, dst)
        self._bump()
        return self.get(item_id)

    def delete(self, item_id: int) -> None:
        it = self._editable(item_id)
        with self.lock, self.db.tx() as db:
            db.con.execute("DELETE FROM items WHERE id = ?", (item_id,))
            self._renumber(db, it["day"], self._order(db, it["day"]))
        self._bump()

    def update(self, item_id: int, changes: dict) -> dict:
        it = self._editable(item_id)
        fields = {}
        if "timing" in changes:
            if (changes["timing"] or "") not in TIMINGS:
                raise ValueError("timing must be '', soft or hard")
            fields["timing"] = changes["timing"] or ""
        if "sched" in changes:
            s = changes["sched"]
            if isinstance(s, str) and s.strip():
                s = parse_clock_time(s)
            fields["sched"] = None if s in (None, "") else float(s)
        if fields.get("timing") and (fields.get("sched", it["sched"]) is None):
            raise ValueError("a timed item needs a scheduled time")
        if "song_id" in changes:
            song = self.db.one("SELECT id, title, artist, ext_id, category FROM songs WHERE id = ?", (changes["song_id"],))
            if not song:
                raise KeyError("no such song")
            fields.update(song_id=song["id"], title=song["title"], artist=song["artist"], ext_id=song["ext_id"],
                          type="song")
        if "title" in changes and it["type"] in ("note", "cue", "stop"):
            fields["title"] = str(changes["title"])[:200]
        if "data" in changes and isinstance(changes["data"], dict):
            fields["data"] = json.dumps({**it["data"], **changes["data"]})
        if not fields:
            raise ValueError("nothing to change")
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.db.x(f"UPDATE items SET {sets} WHERE id = ?", (*fields.values(), item_id))
        self._bump()
        return self.get(item_id)

    def set_state(self, item_id: int, state: str, aired: float | None = None) -> None:
        if aired is not None:
            self.db.x("UPDATE items SET state = ?, aired = ? WHERE id = ?", (state, aired, item_id))
        else:
            self.db.x("UPDATE items SET state = ? WHERE id = ?", (state, item_id))
        self._bump()

    def skip_between(self, cur: dict | None, target: dict) -> int:
        """Mark items waiting between the current item and `target` as skipped."""
        between = []
        node = cur
        while len(between) < 2000:
            nxt = self.next_pending(node, target["day"] if node is None else node["day"], lookahead_days=1,
                                    ensure=False)
            if not nxt:
                return 0                       # target isn't ahead of cur: skip nothing
            if nxt["id"] == target["id"]:
                break
            between.append(nxt["id"])
            node = nxt
        for iid in between:
            self.db.x("UPDATE items SET state = 'skipped' WHERE id = ?", (iid,))
        if between:
            self._bump()
        return len(between)


def parse_mmss(s: str) -> float:
    """'06:00', '59:50', '6' (minutes) -> seconds into the hour."""
    s = str(s).strip()
    m = s.split(":")
    if not 1 <= len(m) <= 2 or not all(p.strip().replace(".", "", 1).isdigit() for p in m):
        raise ValueError(f"can't read {s!r} as mm:ss")
    secs = int(m[0]) * 60 + (float(m[1]) if len(m) == 2 else 0)
    if not 0 <= secs <= 3600 or (len(m) == 2 and float(m[1]) >= 60):
        raise ValueError(f"{s!r} isn't a time within the hour (mm:ss)")
    return secs


def parse_clock_time(s: str) -> float:
    """'14:03', '2:03:30 PM', '14:03:30.5' -> seconds after midnight."""
    s = s.strip().upper()
    pm = s.endswith("PM")
    am = s.endswith("AM")
    s = s.replace("AM", "").replace("PM", "").strip()
    parts = s.split(":")
    if not 2 <= len(parts) <= 3:
        raise ValueError(f"can't read the time {s!r}")
    h, m = int(parts[0]), int(parts[1])
    sec = float(parts[2]) if len(parts) == 3 else 0.0
    if pm and h < 12:
        h += 12
    if am and h == 12:
        h = 0
    if not (0 <= h <= 24 and 0 <= m < 60 and 0 <= sec < 61):
        raise ValueError(f"can't read the time {s!r}")
    return h * 3600 + m * 60 + sec
