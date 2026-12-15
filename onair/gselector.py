"""Import music logs exported by GSelector (or any scheduler that writes a text log).

GSelector's automation export layout is set up per station, so this reads the common
shapes and lets the layout be described in Settings:

  delimited   CSV / tab / pipe / semicolon. A header row is recognised by its names
              (Time, Song ID / Cart / Cut, Title, Artist, Length, Type, Category...).
              Without a header, `delimited_columns` gives the order.
  fixed       fixed-width text: `fixed_columns` = "time:0-8, id:9-17, title:18-48, ..."
              (character positions, counted from 0, end not included)
  xml         any XML with one element per log entry, fields as child elements or
              attributes with the same kinds of names

Each entry is matched to the library by its ID (the song's ext_id, from a tag or the
file name), and then by artist + title. Lines that aren't songs become notes, and
stopset/break lines become cues (fire the "break" action). Times are kept, and the
first item of each hour becomes a soft-timed start (setting `soft_hours`).
"""
from __future__ import annotations

import csv
import datetime as dt
import fnmatch
import io
import logging
import os
import re
import threading
import xml.etree.ElementTree as ET

from .logs import parse_clock_time

log = logging.getLogger("onair.gselector")

FIELDS = {
    "time": ("time", "airtime", "air time", "sched", "scheduled", "scheduled time", "start", "start time",
             "hour:min:sec", "time of day", "airtimestart"),
    "id": ("id", "songid", "song id", "song #", "song no", "song number", "cart", "cart #", "cartno", "cart no",
           "cut", "cut id", "cutid", "cut #", "gsid", "media id", "mediaid", "asset", "asset id", "number", "song_id"),
    "title": ("title", "song", "song title", "songtitle", "name", "description"),
    "artist": ("artist", "artists", "performer", "artist name", "artistname", "keyword artist"),
    "length": ("length", "len", "runtime", "run time", "duration", "dur", "time length", "songlength", "song length"),
    "type": ("type", "element", "event type", "eventtype", "item type", "kind"),
    "category": ("category", "cat", "category code", "categorycode", "code"),
}
_LOOKUP = {re.sub(r"[^a-z0-9#]", "", n): f for f, names in FIELDS.items() for n in names}
BREAK_RX = re.compile(r"(?i)\b(stop\s*set|stopset|break|spots?|commercials?|traffic|avail)\b")
NOTE_RX = re.compile(r"(?i)^(note|comment|marker|text|hour|log note|remark)")


def _field_name(h: str) -> str | None:
    return _LOOKUP.get(re.sub(r"[^a-z0-9#]", "", (h or "").strip().lower()))


def parse_length(s: str | None) -> float | None:
    s = (s or "").strip()
    if not s:
        return None
    try:
        if ":" in s:
            parts = [float(p) for p in s.split(":")]
            v = 0.0
            for p in parts:
                v = v * 60 + p
            return v
        v = float(s)
        return v / 1000 if v > 3600 else v          # milliseconds in some exports
    except ValueError:
        return None


def parse_time(s: str | None) -> float | None:
    s = (s or "").strip()
    if not s or not re.search(r"\d:\d", s):
        return None
    try:
        return parse_clock_time(re.sub(r"^\D+", "", s))
    except ValueError:
        return None


# ------------------------------------------------------------------ parsing
def parse(text: str, settings: dict) -> list[dict]:
    """Raw log entries: dicts with any of time/id/title/artist/length/type/category + raw."""
    fmt = settings.get("format") or "auto"
    body = text.lstrip("\ufeff")
    if fmt == "xml" or (fmt == "auto" and body.lstrip().startswith("<")):
        return _parse_xml(body)
    if fmt == "fixed":
        return _parse_fixed(body, settings.get("fixed_columns") or "")
    rows = _parse_delimited(body, settings.get("delimited_columns") or "", strict=fmt == "delimited")
    if rows is not None:
        return rows
    if settings.get("fixed_columns"):
        return _parse_fixed(body, settings["fixed_columns"])
    raise ValueError("couldn't tell how this log is laid out: set the format in Settings → GSelector import")


def _parse_delimited(text: str, columns: str, strict: bool) -> list[dict] | None:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    sample = "\n".join(lines[:20])
    counts = {d: min(ln.count(d) for ln in lines[: min(10, len(lines))]) for d in (",", "\t", "|", ";")}
    delim, n = max(counts.items(), key=lambda kv: kv[1])
    if n == 0:
        if strict:
            raise ValueError("no delimiter (comma, tab, | or ;) found on every line")
        return None
    try:
        delim = csv.Sniffer().sniff(sample, delimiters=delim).delimiter
    except csv.Error:
        pass
    rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
    header = [_field_name(h) for h in rows[0]]
    if sum(1 for h in header if h) >= 2:
        names, data = header, rows[1:]
    else:
        names = [_field_name(c) or c.strip().lower() for c in columns.split(",")]
        if not any(names):
            if strict:
                raise ValueError("no header row: set the column order in Settings")
            return None
        data = rows
    out = []
    for r in data:
        e = {"raw": delim.join(r)}
        for name, val in zip(names, r):
            if name and val.strip() and name not in e:
                e[name] = val.strip()
        out.append(e)
    return out


def _parse_fixed(text: str, spec: str) -> list[dict]:
    cols = []
    for part in spec.split(","):
        m = re.fullmatch(r"\s*([A-Za-z #_]+)\s*:\s*(\d+)\s*-\s*(\d+)\s*", part)
        if not m:
            if part.strip():
                raise ValueError(f"fixed columns: can't read {part.strip()!r} (use name:start-end)")
            continue
        name = _field_name(m.group(1)) or m.group(1).strip().lower()
        cols.append((name, int(m.group(2)), int(m.group(3))))
    if not cols:
        raise ValueError("fixed columns aren't set (Settings → GSelector import)")
    out = []
    for ln in text.splitlines():
        if not ln.strip():
            continue
        e = {"raw": ln.rstrip()}
        for name, a, b in cols:
            v = ln[a:b].strip()
            if v:
                e[name] = v
        out.append(e)
    return out


def _parse_xml(text: str) -> list[dict]:
    if len(text) > 50_000_000 or "<!ENTITY" in text[:5000].upper():
        raise ValueError("this XML isn't a log export (too large, or has entity definitions)")
    root = ET.fromstring(text)

    def fields(el):
        f = {}
        for k, v in el.attrib.items():
            n = _field_name(k.split("}")[-1])
            if n and v.strip():
                f.setdefault(n, v.strip())
        for ch in el:
            n = _field_name(ch.tag.split("}")[-1])
            if n and (ch.text or "").strip() and len(ch) == 0:
                f.setdefault(n, ch.text.strip())
        return f

    best, best_n = None, 0
    for parent in root.iter():
        kids = list(parent)
        n = sum(1 for k in kids if len(fields(k)) >= 2)
        if n > best_n:
            best, best_n = parent, n
    if best is None:
        return []
    out = []
    for k in best:
        f = fields(k)
        if f:
            f["raw"] = ET.tostring(k, encoding="unicode")[:300]
            out.append(f)
    return out


# ------------------------------------------------------------------ matching
def _norm(s: str | None) -> str:
    s = (s or "").lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", "", s)
    return re.sub(r"[^a-z0-9]", "", re.sub(r"^the\s+", "", s.strip()))


class Matcher:
    def __init__(self, db):
        rows = db.q("SELECT id, title, artist, ext_id, category, duration FROM songs WHERE missing = 0")
        self.by_id, self.by_name = {}, {}
        for r in rows:
            if r["ext_id"]:
                self.by_id.setdefault(r["ext_id"].strip().lower(), r)
                self.by_id.setdefault(r["ext_id"].strip().lstrip("0").lower(), r)
            self.by_name.setdefault((_norm(r["artist"]), _norm(r["title"])), r)
            self.by_name.setdefault(("", _norm(r["title"])), r)

    def match(self, e: dict, mode: str) -> dict | None:
        if mode in ("id", "id_then_title") and e.get("id"):
            k = e["id"].strip().lower()
            r = self.by_id.get(k) or self.by_id.get(k.lstrip("0"))
            if r or mode == "id":
                return r
        if mode in ("title", "id_then_title") and e.get("title"):
            return self.by_name.get((_norm(e.get("artist")), _norm(e["title"]))) or \
                (self.by_name.get(("", _norm(e["title"]))) if not e.get("artist") else None)
        return None


def rematch(db, logs) -> int:
    """Waiting log songs that weren't in the library: try again (after files were added)."""
    rows = db.q("SELECT id, ext_id, title, artist FROM items WHERE type = 'song' AND song_id IS NULL "
                "AND state = 'pending'")
    if not rows:
        return 0
    m = Matcher(db)
    mode = db.settings()["gselector"].get("match") or "id_then_title"
    n = 0
    for r in rows:
        song = m.match({"id": r["ext_id"], "title": r["title"], "artist": r["artist"]}, mode)
        if song:
            db.x("UPDATE items SET song_id = ?, title = ?, artist = ?, category = COALESCE(category, ?) WHERE id = ?",
                 (song["id"], song["title"], song["artist"], song["category"], r["id"]))
            n += 1
    if n:
        logs._bump()
        log.info("found %d log songs that weren't in the library before", n)
    return n


def to_items(entries: list[dict], db, settings: dict) -> tuple[list[dict], dict]:
    """Log entries -> day log items, plus a summary for the import preview."""
    m = Matcher(db)
    mode = settings.get("match") or "id_then_title"
    items, unmatched = [], []
    last_hour = None
    for e in entries:
        t = parse_time(e.get("time"))
        typ = (e.get("type") or "").strip()
        text = " ".join(filter(None, (e.get("title"), e.get("artist"), typ)))
        if not (e.get("id") or e.get("title")):
            if BREAK_RX.search(e.get("raw", "")) and t is not None:
                items.append({"type": "cue", "title": "Break", "sched": t, "data": {"action": "break", "raw": e["raw"]}})
            continue
        if typ and NOTE_RX.match(typ):
            items.append({"type": "note", "title": text[:200], "sched": t, "data": {"raw": e.get("raw", "")}})
            continue
        if BREAK_RX.search(typ) or (not e.get("artist") and BREAK_RX.fullmatch((e.get("title") or "").strip())):
            items.append({"type": "cue", "title": e.get("title") or "Break", "sched": t,
                          "length": parse_length(e.get("length")), "data": {"action": "break", "raw": e.get("raw", "")}})
            continue
        song = m.match(e, mode)
        it = {"type": "song", "sched": t, "title": (song or {}).get("title") or e.get("title"),
              "artist": (song or {}).get("artist") or e.get("artist"), "ext_id": e.get("id") or (song or {}).get("ext_id"),
              "song_id": song["id"] if song else None, "category": (song or {}).get("category") or e.get("category"),
              "length": parse_length(e.get("length")), "data": {"raw": e.get("raw", "")[:300]}}
        if not song:
            it["data"]["unmatched"] = True
            unmatched.append({"id": e.get("id"), "title": e.get("title"), "artist": e.get("artist"),
                              "time": e.get("time")})
        if settings.get("soft_hours", True) and t is not None:
            hour = int(t // 3600)
            if hour != last_hour:
                it["timing"] = "soft"
                last_hour = hour
        items.append(it)
    songs = sum(1 for i in items if i["type"] == "song")
    return items, {"entries": len(entries), "items": len(items), "songs": songs, "matched": songs - len(unmatched),
                   "unmatched": unmatched[:200], "unmatched_count": len(unmatched),
                   "first": items[0].get("sched") if items else None,
                   "breaks": sum(1 for i in items if i["type"] == "cue")}


def read_text(path_or_bytes) -> str:
    raw = path_or_bytes if isinstance(path_or_bytes, bytes) else open(path_or_bytes, "rb").read()
    for enc in ("utf-8-sig", "utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


# ------------------------------------------------------------------ drop folder
def file_for_day(folder: str, pattern: str, day: str) -> str | None:
    d = dt.date.fromisoformat(day)
    pat = (pattern.replace("{YYYY}", f"{d.year:04d}").replace("{YY}", f"{d.year % 100:02d}")
           .replace("{MM}", f"{d.month:02d}").replace("{DD}", f"{d.day:02d}"))
    try:
        names = [n for n in os.listdir(folder) if fnmatch.fnmatch(n.lower(), pat.lower())
                 and os.path.isfile(os.path.join(folder, n))]
    except OSError:
        return None
    if not names:
        return None
    return max((os.path.join(folder, n) for n in names), key=os.path.getmtime)


class Importer:
    """Loads GSelector logs from the drop folder as they arrive."""

    def __init__(self, db, logs):
        self.db = db
        self.logs = logs
        self.last = {}          # day -> {"file", "result", "error"}
        self.lock = threading.Lock()

    def import_text(self, text: str, day: str, by: str, source_file: str | None = None,
                    source_mtime: float | None = None, dry_run: bool = False) -> dict:
        s = self.db.settings()["gselector"]
        items, summary = to_items(parse(text, s), self.db, s)
        if not items:
            raise ValueError("no log entries found in that file: check the format in Settings → GSelector import")
        if dry_run:
            return {**summary, "preview": items[:400]}
        res = self.logs.replace_day(day, items, "gselector", by, source_file, source_mtime)
        log.info("GSelector log for %s loaded from %s by %s: %d songs (%d not in the library), %d items dropped "
                 "as past", day, source_file or "upload", by, summary["songs"], summary["unmatched_count"],
                 res["dropped"])
        return {**summary, **res}

    def try_day(self, day: str, started: bool) -> dict | None:
        """Import the drop-folder file for `day` if there's a new one. `started`: the day is on air."""
        s = self.db.settings()["gselector"]
        if not s.get("auto_import") or not s.get("folder"):
            return None
        path = file_for_day(s["folder"], s.get("pattern") or "*{YYYY}{MM}{DD}*", day)
        if not path:
            return None
        mtime = os.path.getmtime(path)
        info = self.db.one("SELECT * FROM days WHERE day = ?", (day,))
        if info and info["source"] == "gselector" and info["source_file"] == path and info["source_mtime"] == mtime:
            return None
        if info and info["source"] == "gselector" and started:
            key = (path, mtime)
            if self.last.get(day, {}).get("noted") != key:
                log.warning("a newer GSelector log for %s (today) arrived; reload it from Logs to use it", day)
                self.last.setdefault(day, {})["noted"] = key
            return None
        if info and info["source"] == "manual" and not started:
            pass                                  # an empty day made by hand edits: a real log replaces it
        try:
            res = self.import_text(read_text(path), day, "drop folder", path, mtime)
            self.last[day] = {"file": path, "result": res}
            return res
        except Exception as e:  # noqa: BLE001 - report and keep going
            self.last[day] = {"file": path, "error": str(e)}
            log.error("GSelector log %s couldn't be loaded: %s", path, e)
            return None
