"""Category scheduler: builds a day's log from clocks, or picks one song on demand.

Categories hold songs (music) or imaging (IDs, liners, sweepers). Each category has
separation rules: the same title (by any artist, so two versions of "Silent Night"
count) won't repeat within `title_sep_min`, and the same artist won't play within
`artist_sep_min` of another of their songs. Among the songs that pass, the one that
has rested longest wins (with a little randomness among the top few, so rotations
don't lock into a fixed order). If nothing passes, the artist rule is relaxed first
(but never to the same artist back to back), then the title rule, so a small category
never leaves a hole.

With the hour format on (settings "hours"), each hour's music runs from the start
mark to the end mark: the last songs are chosen so the hour's music is as close as
possible to the window, and the player's time scaling takes up the rest.

A clock is an hour template: an ordered list of slots. Slot kinds:
  {"type": "category", "category": "Power"}
  {"type": "song", "song_id": 12}
  {"type": "note", "title": "..."}         {"type": "stop"}
  {"type": "cue", "title": "...", "action": "break"}
Any slot may add "at": "mm:ss" with "timing": "soft" | "hard".
The weekly grid assigns a clock to each day-of-week and hour. An hour whose slots
run short is topped up from its last music category, so auto logs fill the hour.
"""
from __future__ import annotations

import datetime as dt
import json
import random
import re
import time

from .logs import item_length, parse_mmss

DEFAULT_CLOCK = "Default"


def norm_artist(a: str | None) -> str:
    a = (a or "").lower()
    a = re.split(r"\s+(?:feat\.?|ft\.?|featuring|with|&|and|x|vs\.?)\s+", a)[0]
    return re.sub(r"^the\s+|[^a-z0-9]", "", a)


def norm_title(t: str | None) -> str:
    t = re.sub(r"\(.*?\)|\[.*?\]", "", (t or "").lower())
    return re.sub(r"[^a-z0-9]", "", t.replace("&", "and"))


def full_length(s: dict) -> float:
    """Seconds from cue in to the song's end (how long it runs if nothing follows it)."""
    return max(0.0, (s.get("cue_out") or s.get("duration") or 0) - (s.get("cue_in") or 0))


class Scheduler:
    def __init__(self, db, logs, rng: random.Random | None = None):
        self.db = db
        self.logs = logs
        self.rng = rng or random.Random()

    # ------------------------------------------------------------ setup data
    def categories(self) -> list[dict]:
        rows = self.db.q("SELECT c.*, (SELECT COUNT(*) FROM songs s WHERE s.category = c.name AND s.enabled = 1 "
                         "AND s.missing = 0) AS songs FROM categories c ORDER BY kind DESC, name COLLATE NOCASE")
        return rows

    def save_category(self, c: dict, old_name: str | None = None) -> None:
        name = (c.get("name") or "").strip()
        if not name or len(name) > 60:
            raise ValueError("a category needs a name (up to 60 characters)")
        kind = c.get("kind") or "music"
        if kind not in ("music", "imaging"):
            raise ValueError("kind must be music or imaging")
        args = (name, c.get("color"), kind, float(c.get("artist_sep_min") or 0), float(c.get("title_sep_min") or 0),
                c.get("notes"))
        with self.db.tx() as db:
            if old_name and old_name != name:
                if db.con.execute("SELECT 1 FROM categories WHERE name = ?", (name,)).fetchone():
                    raise ValueError(f"there's already a category called {name}")
                db.con.execute("UPDATE categories SET name = ? WHERE name = ?", (name, old_name))
                db.con.execute("UPDATE songs SET category = ? WHERE category = ?", (name, old_name))
                for r in db.con.execute("SELECT name, slots FROM clocks").fetchall():
                    slots = json.loads(r[1])
                    for s in slots:
                        if s.get("category") == old_name:
                            s["category"] = name
                    db.con.execute("UPDATE clocks SET slots = ? WHERE name = ?", (json.dumps(slots), r[0]))
            db.con.execute("INSERT OR REPLACE INTO categories (name, color, kind, artist_sep_min, title_sep_min, notes) "
                           "VALUES (?, ?, ?, ?, ?, ?)", args)

    def delete_category(self, name: str) -> None:
        n = self.db.one("SELECT COUNT(*) AS n FROM songs WHERE category = ? AND missing = 0", (name,))["n"]
        if n:
            raise ValueError(f"{name} still has {n} songs; move them to another category first")
        self.db.x("DELETE FROM categories WHERE name = ?", (name,))

    def clocks(self) -> list[dict]:
        return [{"name": r["name"], "slots": json.loads(r["slots"])} for r in
                self.db.q("SELECT * FROM clocks ORDER BY name COLLATE NOCASE")]

    def save_clock(self, name: str, slots: list[dict], old_name: str | None = None) -> None:
        name = (name or "").strip()
        if not name or len(name) > 60:
            raise ValueError("a clock needs a name (up to 60 characters)")
        cats = {c["name"] for c in self.categories()}
        clean = []
        for i, s in enumerate(slots or []):
            t = s.get("type")
            if t == "category":
                if s.get("category") not in cats:
                    raise ValueError(f"slot {i + 1}: no category called {s.get('category')!r}")
                c = {"type": t, "category": s["category"]}
            elif t == "song":
                c = {"type": t, "song_id": int(s["song_id"])}
            elif t in ("note", "stop", "cue"):
                c = {"type": t, "title": str(s.get("title") or "")[:200]}
                if t == "cue":
                    c["action"] = str(s.get("action") or "")[:60]
            else:
                raise ValueError(f"slot {i + 1}: type must be category, song, note, stop or cue")
            if s.get("at"):
                m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(s["at"]))
                if not m or int(m.group(1)) > 59 or int(m.group(2)) > 59:
                    raise ValueError(f"slot {i + 1}: time must be mm:ss within the hour")
                c["at"] = f"{int(m.group(1)):02d}:{m.group(2)}"
                c["timing"] = s.get("timing") if s.get("timing") in ("soft", "hard") else "soft"
            clean.append(c)
        with self.db.tx() as db:
            if old_name and old_name != name:
                db.con.execute("DELETE FROM clocks WHERE name = ?", (old_name,))
                db.con.execute("UPDATE grid SET clock = ? WHERE clock = ?", (name, old_name))
            db.con.execute("INSERT OR REPLACE INTO clocks (name, slots) VALUES (?, ?)", (name, json.dumps(clean)))

    def delete_clock(self, name: str) -> None:
        with self.db.tx() as db:
            db.con.execute("DELETE FROM clocks WHERE name = ?", (name,))
            db.con.execute("DELETE FROM grid WHERE clock = ?", (name,))

    def grid(self) -> list[list[str | None]]:
        g = [[None] * 24 for _ in range(7)]
        for r in self.db.q("SELECT * FROM grid"):
            if 0 <= r["dow"] < 7 and 0 <= r["hour"] < 24:
                g[r["dow"]][r["hour"]] = r["clock"]
        return g

    def save_grid(self, g: list[list[str | None]]) -> None:
        names = {c["name"] for c in self.clocks()}
        with self.db.tx() as db:
            db.con.execute("DELETE FROM grid")
            for dow in range(7):
                for hour in range(24):
                    name = (g[dow][hour] if dow < len(g) and hour < len(g[dow]) else None) or None
                    if name and name not in names:
                        raise ValueError(f"no clock called {name!r}")
                    if name:
                        db.con.execute("INSERT INTO grid (dow, hour, clock) VALUES (?, ?, ?)", (dow, hour, name))

    def clock_for(self, day: str, hour: int) -> list[dict]:
        dow = dt.date.fromisoformat(day).weekday()
        r = self.db.one("SELECT c.slots FROM grid g JOIN clocks c ON c.name = g.clock WHERE g.dow = ? AND g.hour = ?",
                        (dow, hour))
        if r:
            return json.loads(r["slots"])
        r = self.db.one("SELECT slots FROM clocks WHERE name = ?", (DEFAULT_CLOCK,))
        if r:
            return json.loads(r["slots"])
        return self.builtin_clock()

    def builtin_clock(self) -> list[dict]:
        """No clocks set up yet: an ID at the top, then music categories in turn."""
        cats = [c for c in self.categories() if c["songs"]]
        music = [c["name"] for c in cats if c["kind"] == "music"]
        imaging = [c["name"] for c in cats if c["kind"] == "imaging"]
        ids = next((c for c in imaging if re.search(r"(?i)\bids?\b|legal", c)), imaging[0] if imaging else None)
        slots = [{"type": "category", "category": ids}] if ids else []
        slots += [{"type": "category", "category": music[i % len(music)]} for i in range(12)] if music else []
        return slots

    # ------------------------------------------------------------ picking
    def _history(self, t0: float, t1: float) -> tuple[dict, dict, dict]:
        """Times each song, artist and title aired or is scheduled around [t0, t1]."""
        songs: dict[int, list[float]] = {}
        artists: dict[str, list[float]] = {}
        titles: dict[str, list[float]] = {}
        for r in self.db.q("SELECT song_id, artist, title, started FROM plays WHERE started >= ? AND song_id IS NOT NULL",
                           (t0 - 86400 * 7,)):
            songs.setdefault(r["song_id"], []).append(r["started"])
            artists.setdefault(norm_artist(r["artist"]), []).append(r["started"])
            titles.setdefault(norm_title(r["title"]), []).append(r["started"])
        d0 = self.logs.today(t0 - 86400)
        for r in self.db.q("SELECT day, sched, song_id, artist, title FROM items WHERE day >= ? AND day <= ? AND "
                           "song_id IS NOT NULL AND sched IS NOT NULL AND state IN ('pending', 'playing')",
                           (d0, self.logs.today(t1 + 86400))):
            t = self.logs.day_start(r["day"]) + r["sched"]
            songs.setdefault(r["song_id"], []).append(t)
            artists.setdefault(norm_artist(r["artist"]), []).append(t)
            titles.setdefault(norm_title(r["title"]), []).append(t)
        return songs, artists, titles

    def pick(self, category: str, at: float, history=None, exclude: set | None = None,
             fit: float | None = None, fresh: tuple[float, float] | None = None) -> dict | None:
        """The best song in `category` to air at unix time `at`. With `fit` (seconds), among the songs
        that keep separation, the one whose length is closest to it. With `fresh` (t0, t1): songs that
        haven't aired and aren't in the log between t0 and t1 (e.g. today) come first, as long as they
        keep artist separation at least loosely; title separation always comes first."""
        cat = self.db.one("SELECT * FROM categories WHERE name = ?", (category,))
        if not cat:
            return None
        cands = self.db.q("SELECT id, title, artist, ext_id, category, duration, cue_in, segue, cue_out "
                          "FROM songs WHERE category = ? AND enabled = 1 AND missing = 0 AND duration > 0", (category,))
        if exclude:
            cands = [c for c in cands if c["id"] not in exclude] or cands
        if not cands:
            return None
        songs, artists, titles = history if history is not None else self._history(at - 3600, at + 3600)
        tsep = (cat["title_sep_min"] or 0) * 60
        asep = (cat["artist_sep_min"] or 0) * 60
        near = 15 * 60                                   # never the same artist or title this close

        def gap(times):
            return min((abs(at - t) for t in times), default=float("inf"))

        scored = []
        for c in cands:
            tg = min(gap(songs.get(c["id"], ())), gap(titles.get(norm_title(c["title"]), ())))
            ag = gap(artists.get(norm_artist(c["artist"]), ())) if c["artist"] else float("inf")
            rank = 0 if tg >= tsep and ag >= asep else 1 if tg >= tsep and ag >= near else 2 if tg >= tsep \
                else 3 if tg >= near and ag >= near else 4 if tg > 60 else 5
            last = max((t for t in songs.get(c["id"], ()) if t <= at), default=0)
            if fresh:
                used = any(fresh[0] <= t < fresh[1] for t in songs.get(c["id"], ())) or \
                    any(fresh[0] <= t < fresh[1] for t in titles.get(norm_title(c["title"]), ()))
                rank = (0 if rank <= 1 else rank, used, rank)
            scored.append((rank, last, c))
        best = min(s[0] for s in scored)
        pool = sorted((s for s in scored if s[0] == best), key=lambda s: s[1])
        if fit is not None:
            rested = pool[: max(3, len(pool) * 2 // 3)]   # fit by length among the better-rested songs
            return min(rested, key=lambda s: abs(full_length(s[2]) - fit))[2]
        top = pool[: max(1, min(3, len(pool) // 4 + 1))]
        return self.rng.choice(top)[2]

    def _record(self, history, song: dict, at: float) -> None:
        songs, artists, titles = history
        songs.setdefault(song["id"], []).append(at)
        artists.setdefault(norm_artist(song["artist"]), []).append(at)
        titles.setdefault(norm_title(song["title"]), []).append(at)

    # ------------------------------------------------------------ building a day
    def build_day(self, day: str) -> list[dict]:
        start = self.logs.day_start(day)
        history = self._history(start, start + 86400)
        out: list[dict] = []
        hours = self.db.settings().get("hours") or {}
        fmt = bool(hours.get("on"))
        if fmt:
            m0, m1 = parse_mmss(hours.get("start") or "0:00"), parse_mmss(hours.get("end") or "60:00")
            stretch = float(hours.get("max_stretch_pct", 4.0)) / 100
        for hour in range(24):
            h0 = hour * 3600.0
            t = h0 + (m0 if fmt else 0)
            slots = self.clock_for(day, hour)
            fill_cat = None
            first = True
            for s in slots:
                at = None
                if s.get("at"):
                    mm, ss = s["at"].split(":")
                    at = h0 + int(mm) * 60 + int(ss)
                item = self._slot_item(s, start + (at if at is not None else t), history)
                if item is None:
                    continue
                if s["type"] == "category" and self._kind(s["category"]) == "music":
                    fill_cat = s["category"]
                if at is not None:
                    item.update(sched=at, timing=s.get("timing") or "soft")
                    t = max(t, at)
                elif first:
                    item.update(sched=t, timing="soft")
                else:
                    item["sched"] = round(t, 1)
                first = False
                out.append(item)
                t += item_length(item)
            # top the hour up from its last music category
            guard = 0
            if not fmt:
                while fill_cat and t < h0 + 3600 - 45 and guard < 40:
                    guard += 1
                    item = self._slot_item({"type": "category", "category": fill_cat}, start + t, history)
                    if not item:
                        break
                    item["sched"] = round(t, 1)
                    item["data"] = {"fill": True}
                    out.append(item)
                    t += item_length(item)
                continue
            # hour format: fill to the end mark, choosing the last songs to fit the time left
            end = h0 + m1
            longest = max((full_length(s) for s in self.db.q(
                "SELECT duration, cue_in, cue_out FROM songs WHERE category = ? AND enabled = 1 AND missing = 0",
                (fill_cat,))), default=0) if fill_cat else 0
            while fill_cat and guard < 60:
                guard += 1
                left = end - t
                if left <= (end - h0 - m0) * stretch * 0.25:      # close enough: scaling takes up the rest
                    break
                fit = left if left <= longest * 1.6 else None
                item = self._slot_item({"type": "category", "category": fill_cat}, start + t, history, fit=fit)
                if not item:
                    break
                if fit is not None and full_length(item) - left > left:
                    self._unrecord(history, item, start + t)       # adding it would overshoot more than stopping short
                    break
                item["sched"] = round(t, 1)
                item["data"] = {"fill": True}
                out.append(item)
                t += item_length(item)
                if fit is not None and abs(full_length(item) - left) <= (end - h0 - m0) * stretch * 0.5:
                    break                                          # it lands on the end mark (scaled)
        return out

    def _unrecord(self, history, item: dict, at: float) -> None:
        songs, artists, titles = history
        for d, k in ((songs, item["song_id"]), (artists, norm_artist(item["artist"])), (titles, norm_title(item["title"]))):
            if at in d.get(k, ()):
                d[k].remove(at)

    def _kind(self, category: str) -> str:
        r = self.db.one("SELECT kind FROM categories WHERE name = ?", (category,))
        return r["kind"] if r else "music"

    def _slot_item(self, s: dict, at: float, history, fit: float | None = None) -> dict | None:
        t = s["type"]
        if t == "category":
            song = self.pick(s["category"], at, history, fit=fit)
            if not song:
                return None
            self._record(history, song, at)
            return {"type": "song", "song_id": song["id"], "category": s["category"], "title": song["title"],
                    "artist": song["artist"], "ext_id": song["ext_id"], "duration": song["duration"],
                    "cue_in": song["cue_in"], "segue": song["segue"], "cue_out": song["cue_out"]}
        if t == "song":
            song = self.db.one("SELECT * FROM songs WHERE id = ? AND missing = 0", (s["song_id"],))
            if not song:
                return None
            self._record(history, song, at)
            return {"type": "song", "song_id": song["id"], "category": song["category"], "title": song["title"],
                    "artist": song["artist"], "ext_id": song["ext_id"], "duration": song["duration"],
                    "cue_in": song["cue_in"], "segue": song["segue"], "cue_out": song["cue_out"]}
        it = {"type": t, "title": s.get("title") or {"stop": "Stop", "cue": "Cue"}.get(t, "")}
        if t == "cue":
            it["data"] = {"action": s.get("action") or ""}
        return it

    def generate_day(self, day: str, by: str = "scheduler") -> dict:
        items = self.build_day(day)
        for it in items:
            for k in ("duration", "cue_in", "segue", "cue_out"):
                it.pop(k, None)
        res = self.logs.replace_day(day, items, "auto", by)
        res["songs"] = sum(1 for i in items if i["type"] == "song")
        return res

    def pick_now(self, category: str) -> dict | None:
        return self.pick(category, time.time())
