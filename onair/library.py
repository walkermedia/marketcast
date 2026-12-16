"""Music library: finds audio files, reads their tags and works out segue markers.

Scanning is incremental (by size and modification time) and runs in the background.
Each new or changed file gets one ffmpeg pass that reads its tags and decodes it at
8 kHz mono for analysis:

  cue in    first moment above -45 dBFS (skips leading silence)
  cue out   last moment above -50 dBFS (skips trailing silence)
  segue     where a fade-out has dropped 12 dB below the song's loud parts, so the
            next item starts as this one fades; at the end for a cold ending
  loudness  RMS of the audible part; with "level songs" on, each song gets the gain
            that brings it to the target, limited by its peak
  envelope  level every 100 ms, drawn in the marker editor

Intro (where the vocal starts) can't be found reliably by measuring, so it's set by
hand in the library. Markers or a category set by hand survive rescans.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time

import numpy as np

from marketcast.audio import FFMPEG

log = logging.getLogger("onair.library")

AUDIO_EXT = {".mp3", ".flac", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".aif", ".aiff", ".mp2"}
ASR = 8000                  # analysis sample rate
WIN = ASR // 20             # 50 ms windows
ENV_STEP = 2                # envelope point every 2 windows = 100 ms

_TAGS = {"title": "title", "artist": "artist", "album": "album", "date": "year", "year": "year",
         "tdrc": "year", "genre": "genre", "publisher": "label", "label": "label", "organization": "label",
         "tpub": "label", "tsrc": "isrc", "isrc": "isrc", "composer": "composer", "tcom": "composer"}
_EXT_TAGS = ("gselector_id", "gsid", "songid", "song_id", "cart", "cut", "cutid", "cut_id")


def analyze_samples(x: np.ndarray, target_db: float = -16.0) -> dict:
    """Markers and loudness from mono float32 samples at ASR."""
    n = len(x) // WIN
    dur = len(x) / ASR
    if n == 0:
        return {"duration": dur, "cue_in": 0.0, "segue": dur, "cue_out": dur, "loudness_db": None,
                "peak_db": None, "gain_db": 0.0, "envelope": b""}
    w = x[: n * WIN].reshape(n, WIN).astype(np.float64)
    rms = np.sqrt(np.mean(w * w, axis=1)) + 1e-9
    db = 20 * np.log10(rms)
    loud = np.nonzero(db > -45)[0]
    audible = np.nonzero(db > -50)[0]
    if not len(loud):
        return {"duration": dur, "cue_in": 0.0, "segue": dur, "cue_out": dur, "loudness_db": None,
                "peak_db": None, "gain_db": 0.0, "envelope": _envelope(db)}
    cue_in = loud[0] * WIN / ASR
    cue_out = min(dur, (audible[-1] + 1) * WIN / ASR)
    body = db[loud[0]: audible[-1] + 1]
    ref = float(np.percentile(body, 80))
    above = np.nonzero(db > ref - 12)[0]
    segue = (above[-1] + 1) * WIN / ASR if len(above) else cue_out
    segue = float(min(max(segue, cue_in + min(5.0, (cue_out - cue_in) / 2)), cue_out))
    seg = x[int(cue_in * ASR): int(cue_out * ASR)]
    loudness = float(10 * np.log10(np.mean(seg.astype(np.float64) ** 2) + 1e-12))
    peak = float(20 * np.log10(np.max(np.abs(seg)) + 1e-9))
    gain = target_db - loudness
    gain = max(-12.0, min(gain, 6.0, -0.5 - peak + 3.0))   # 8 kHz peaks read ~3 dB low; a limiter catches the rest
    return {"duration": dur, "cue_in": round(cue_in, 2), "segue": round(segue, 2), "cue_out": round(cue_out, 2),
            "loudness_db": round(loudness, 2), "peak_db": round(peak, 2), "gain_db": round(gain, 2),
            "envelope": _envelope(db)}


def _envelope(db: np.ndarray) -> bytes:
    m = len(db) // ENV_STEP
    if not m:
        return b""
    pts = db[: m * ENV_STEP].reshape(m, ENV_STEP).max(axis=1)
    return bytes(np.clip(np.round(pts + 90), 0, 255).astype(np.uint8))


def probe(path: str) -> tuple[dict, np.ndarray]:
    """Tags (lower-case keys) and mono ASR float32 samples, in one ffmpeg pass."""
    fd, meta = tempfile.mkstemp(suffix=".txt", prefix="onair-meta-")
    os.close(fd)
    try:
        cmd = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", path,
               "-f", "ffmetadata", meta, "-map", "0:a:0", "-ac", "1", "-ar", str(ASR), "-f", "f32le", "pipe:1"]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
        if res.returncode != 0 and not res.stdout:
            raise RuntimeError(res.stderr.decode(errors="replace").strip()[-300:] or "ffmpeg failed")
        tags = {}
        with open(meta, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith(";") or "=" not in line or line.startswith("["):
                    continue
                k, _, v = line.rstrip("\n").partition("=")
                k = k.strip().lower()
                if k and k not in tags:
                    tags[k] = v.replace("\\=", "=").replace("\\;", ";").replace("\\#", "#").strip()
        x = np.frombuffer(res.stdout, dtype="<f4")
        if not len(x):
            raise RuntimeError("no audio in the file")
        return tags, x
    finally:
        try:
            os.remove(meta)
        except OSError:
            pass


def guess_from_name(stem: str) -> tuple[str | None, str | None]:
    """'Artist - Title' file names, with an optional leading ID ('12345 Artist - Title')."""
    s = re.sub(r"^[A-Za-z]{0,3}\d{3,}[A-Za-z0-9]*(?:[\s_.]+|\s*-\s*(?=.* - ))", "", stem).replace("_", " ").strip()
    if " - " in s:
        a, _, t = s.partition(" - ")
        return a.strip() or None, t.strip() or None
    return None, s or None


class Library:
    def __init__(self, db, root: str):
        self.db = db
        self.root = os.path.abspath(root)
        self.lock = threading.Lock()
        self.state = {"scanning": False, "found": 0, "done": 0, "new": 0, "changed": 0, "missing": 0,
                      "errors": 0, "last_scan": None, "current": None}
        self._wake = threading.Event()
        self.on_change = None            # called after a scan that found new, changed or missing files

    # ------------------------------------------------------------ paths
    def abspath(self, rel: str) -> str:
        p = os.path.abspath(os.path.join(self.root, rel))
        if not (p == self.root or p.startswith(self.root + os.sep)):
            raise ValueError("path outside the music folder")
        return p

    def _category_for(self, rel: str) -> str:
        parts = rel.split("/")
        return parts[0] if len(parts) > 1 else "Uncategorized"

    # ------------------------------------------------------------ scanning
    def start(self, interval_s: float = 600) -> None:
        threading.Thread(target=self._loop, args=(interval_s,), daemon=True, name="library").start()

    def rescan(self) -> None:
        self._wake.set()

    def _loop(self, interval_s: float) -> None:
        while True:
            try:
                self.scan()
            except Exception:  # noqa: BLE001 - keep scanning on the next round
                log.exception("library scan failed")
            self._wake.wait(interval_s)
            self._wake.clear()

    def scan(self, analyze: bool = True) -> dict:
        with self.lock:
            st = self.state
            st.update(scanning=True, found=0, done=0, new=0, changed=0, missing=0, errors=0)
            try:
                return self._scan(analyze)
            finally:
                st.update(scanning=False, last_scan=time.time(), current=None)

    def _scan(self, analyze: bool) -> dict:
        st = self.state
        seen: dict[str, tuple[float, int]] = {}
        for dirpath, dirs, files in os.walk(self.root):
            dirs[:] = sorted(d for d in dirs if not d.startswith((".", "@", "#")))
            for name in sorted(files):
                if name.startswith(".") or os.path.splitext(name)[1].lower() not in AUDIO_EXT:
                    continue
                full = os.path.join(dirpath, name)
                try:
                    s = os.stat(full)
                except OSError:
                    continue
                seen[os.path.relpath(full, self.root).replace(os.sep, "/")] = (s.st_mtime, s.st_size)
        st["found"] = len(seen)
        known = {r["path"]: r for r in self.db.q("SELECT id, path, mtime, size, missing, analyzed FROM songs")}
        for rel, r in known.items():
            if rel not in seen and not r["missing"]:
                self.db.x("UPDATE songs SET missing = 1 WHERE id = ?", (r["id"],))
                st["missing"] += 1
            elif rel in seen and r["missing"]:
                self.db.x("UPDATE songs SET missing = 0 WHERE id = ?", (r["id"],))
        repaired = self._repair_names()
        todo = []
        for rel, (mtime, size) in seen.items():
            r = known.get(rel)
            if r is None:
                st["new"] += 1
                todo.append(rel)
            elif r["mtime"] != mtime or r["size"] != size or not r["analyzed"]:
                st["changed"] += r["analyzed"]
                todo.append(rel)
            else:
                st["done"] += 1
        for rel in todo:
            st["current"] = rel
            self.add_or_update(rel, *seen[rel], analyze=analyze)
            st["done"] += 1
        if (st["new"] or st["changed"] or st["missing"] or repaired) and self.on_change:
            try:
                self.on_change()
            except Exception:  # noqa: BLE001
                log.exception("after-scan update failed")
        if st["new"] or st["changed"] or st["missing"]:
            log.info("library: %d files, %d new, %d changed, %d missing, %d errors",
                     st["found"], st["new"], st["changed"], st["missing"], st["errors"])
        return dict(st)

    def _repair_names(self) -> int:
        """Songs first read by an older onair, which missed cart numbers like DA1127 or MNX3127 at the front
        of file names: read the number now, and take it off the front of an artist or title guessed from the
        name. The files haven't changed, so the scan wouldn't read them again. Returns how many were fixed."""
        rx = self.db.settings().get("id_from_filename") or r"^$"
        n = 0
        for r in self.db.q("SELECT id, path, artist, title FROM songs WHERE ext_id IS NULL OR ext_id = ''"):
            stem = os.path.splitext(os.path.basename(r["path"]))[0]
            m = re.match(rx, stem)
            ext = (m.group(1) if m.groups() else m.group(0)) if m else None
            if not ext:
                continue
            fields = {"ext_id": ext}
            ga, gt = guess_from_name(stem)

            def led(s):                     # "MNX3127 Mariah Carey" -> True
                return bool(s) and s.startswith(ext) and s[len(ext):len(ext) + 1] in (" ", "_", "-", ".")
            if led(r["artist"]) and ga:
                fields["artist"] = ga
            if led(r["title"]) and gt:
                fields["title"] = gt
                if not r["artist"] and ga:
                    fields["artist"] = ga
            sets = ", ".join(f"{k} = ?" for k in fields)
            self.db.x(f"UPDATE songs SET {sets} WHERE id = ?", (*fields.values(), r["id"]))
            n += 1
        if n:
            log.info("library: read cart numbers from the names of %d songs added before onair knew that format", n)
        return n

    def add_or_update(self, rel: str, mtime: float | None = None, size: int | None = None,
                      analyze: bool = True) -> int:
        full = self.abspath(rel)
        if mtime is None:
            s = os.stat(full)
            mtime, size = s.st_mtime, s.st_size
        row = self.db.one("SELECT * FROM songs WHERE path = ?", (rel,))
        stem = os.path.splitext(os.path.basename(rel))[0]
        fields: dict = {"mtime": mtime, "size": size, "missing": 0, "error": None}
        try:
            tags, x = probe(full)
            settings = self.db.settings()
            a = analyze_samples(x, float(settings.get("target_db", -16))) if analyze else \
                {"duration": len(x) / ASR}
            ga, gt = guess_from_name(stem)
            for k, v in tags.items():
                if k in _TAGS and v and not fields.get(_TAGS[k]):
                    fields[_TAGS[k]] = v[:4] if _TAGS[k] == "year" else v
            fields.setdefault("title", gt or stem)
            fields.setdefault("artist", ga or "")
            ext = next((tags[k] for k in _EXT_TAGS if tags.get(k)), None)
            if not ext:
                m = re.match(settings.get("id_from_filename") or r"^$", stem)
                ext = m.group(1) if m and m.groups() else (m.group(0) if m else None)
            fields["ext_id"] = ext or None
            fields["duration"] = round(a["duration"], 3)
            if analyze:
                fields.update(loudness_db=a["loudness_db"], peak_db=a["peak_db"], gain_db=a["gain_db"],
                              envelope=a["envelope"], analyzed=1)
                if not (row and row["markers_locked"]):
                    fields.update(cue_in=a["cue_in"], segue=a["segue"], cue_out=a["cue_out"])
        except Exception as e:  # noqa: BLE001 - one bad file mustn't stop the scan
            self.state["errors"] += 1
            fields.update(error=str(e)[:300], analyzed=1, enabled=0)
            log.warning("library: %s: %s", rel, e)
        if row:
            if row["ext_id"] and "ext_id" in fields and row["ext_id"] != fields["ext_id"]:
                fields.pop("ext_id")          # keep an ID set by hand
            sets = ", ".join(f"{k} = ?" for k in fields)
            self.db.x(f"UPDATE songs SET {sets} WHERE id = ?", (*fields.values(), row["id"]))
            return row["id"]
        cat = self._category_for(rel)
        self.ensure_category(cat)
        fields.update(path=rel, category=cat, added=time.time())
        cols = ", ".join(fields)
        return self.db.x(f"INSERT INTO songs ({cols}) VALUES ({', '.join('?' * len(fields))})",
                         tuple(fields.values()))

    # ------------------------------------------------------------ uploads
    MAX_UPLOAD = 2 * 1024 ** 3

    @staticmethod
    def clean_name(name: str, what: str) -> str:
        """A single safe path component: no folders, no control or Windows-reserved characters."""
        name = re.sub(r'[\x00-\x1f<>:"|?*]', "_", (name or "").replace("\\", "/").split("/")[-1]).strip().strip(".")
        if not name or name in (".", ".."):
            raise ValueError(f"the {what} name is empty or not allowed")
        return name[:180]

    def upload_info(self) -> dict:
        ok = os.path.isdir(self.root) and os.access(self.root, os.W_OK)
        info = {"writable": ok, "max_bytes": self.MAX_UPLOAD, "extensions": sorted(AUDIO_EXT)}
        if not ok:
            uid = os.geteuid() if hasattr(os, "geteuid") else None
            info["error"] = (f"onair (user id {uid}) can't write to the music folder. On the server, give that user the "
                             f"folder, e.g. sudo chown -R {uid}:{uid} <music folder>, or set ONAIR_UID in the stack to the "
                             "folder's owner, and make sure the stack doesn't mount it read-only (:ro).")
        return info

    def save_upload(self, category: str, filename: str, src, length: int, replace: bool = False) -> dict:
        """Stream `length` bytes from `src` into <music>/<category>/<filename>, then add and analyse it."""
        cat = self.clean_name(category, "category")
        name = self.clean_name(filename, "file")
        ext = os.path.splitext(name)[1].lower()
        if ext not in AUDIO_EXT:
            raise ValueError(f"{name}: not an audio file onair plays ({', '.join(sorted(AUDIO_EXT))})")
        if not 0 < length <= self.MAX_UPLOAD:
            raise ValueError(f"{name}: files must be between 1 byte and {self.MAX_UPLOAD // 1024 ** 3} GB")
        folder = self.abspath(cat)
        rel = f"{cat}/{name}"
        full = self.abspath(rel)
        existed = os.path.exists(full)
        if existed and not replace:
            raise FileExistsError(f"{rel} is already in the library")
        if not os.access(self.root, os.W_OK) or (os.path.isdir(folder) and not os.access(folder, os.W_OK)):
            raise PermissionError(self.upload_info().get("error") or f"can't write to {cat}")
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".upload-", suffix=".part", dir=folder)
        try:
            left = length
            with os.fdopen(fd, "wb") as f:
                while left:
                    chunk = src.read(min(left, 1 << 20))
                    if not chunk:
                        raise ValueError(f"{name}: the upload stopped part-way")
                    f.write(chunk)
                    left -= len(chunk)
            os.chmod(tmp, 0o644)
            os.replace(tmp, full)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        try:
            sid = self.add_or_update(rel)
        except sqlite3.IntegrityError:      # a library scan added it at the same moment
            sid = self.add_or_update(rel)
        song = self.get(sid)
        if song and song["error"] and not existed:
            os.remove(full)
            self.db.x("DELETE FROM songs WHERE id = ?", (sid,))
            log.warning("library: rejected upload %s: %s", rel, song["error"])
            raise ValueError(f"{name}: couldn't be read as audio (damaged, or not really an audio file)")
        if self.on_change:
            try:
                self.on_change()
            except Exception:  # noqa: BLE001
                log.exception("after-upload update failed")
        log.info("library: %s %s", "replaced" if existed else "uploaded", rel)
        return {"id": sid, "path": rel, "replaced": existed, "title": song["title"], "artist": song["artist"],
                "category": song["category"], "duration": song["duration"]}

    def ensure_category(self, name: str) -> None:
        if not name:
            return
        s = self.db.settings()
        kind = "imaging" if re.search(r"(?i)\b(ids?|legal|liners?|sweep|imaging|jingles?|promos?|drops?)\b", name) \
            else "music"
        self.db.x("INSERT OR IGNORE INTO categories (name, color, kind, artist_sep_min, title_sep_min) "
                  "VALUES (?, ?, ?, ?, ?)",
                  (name, None, kind, 0 if kind == "imaging" else s["default_artist_sep_min"],
                   30 if kind == "imaging" else s["default_title_sep_min"]))

    # ------------------------------------------------------------ queries
    def get(self, song_id: int) -> dict | None:
        return self.db.one("SELECT * FROM songs WHERE id = ?", (song_id,))

    def search(self, text: str = "", category: str | None = None, limit: int = 100, offset: int = 0,
               include_disabled: bool = True) -> dict:
        where, args = ["missing = 0"], []
        for word in (text or "").split():
            where.append("(title LIKE ? OR artist LIKE ? OR album LIKE ? OR ext_id = ? OR path LIKE ?)")
            w = f"%{word}%"
            args += [w, w, w, word, w]
        if category:
            where.append("category = ?")
            args.append(category)
        if not include_disabled:
            where.append("enabled = 1")
        sql = " AND ".join(where)
        total = self.db.one(f"SELECT COUNT(*) AS n FROM songs WHERE {sql}", args)["n"]
        rows = self.db.q(f"SELECT id, path, title, artist, album, year, category, ext_id, duration, intro, "
                         f"segue, cue_in, cue_out, enabled, error, analyzed FROM songs WHERE {sql} "
                         f"ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE LIMIT ? OFFSET ?",
                         (*args, limit, offset))
        return {"total": total, "songs": rows}

    def update(self, song_id: int, changes: dict) -> dict:
        allowed = {"title", "artist", "album", "year", "genre", "label", "isrc", "composer", "ext_id",
                   "category", "cue_in", "intro", "segue", "cue_out", "gain_db", "enabled"}
        fields = {k: v for k, v in changes.items() if k in allowed}
        if not fields:
            raise ValueError("nothing to change")
        song = self.get(song_id)
        if not song:
            raise KeyError("no such song")
        dur = song["duration"] or 0
        for k in ("cue_in", "intro", "segue", "cue_out", "gain_db"):
            if k in fields:
                fields[k] = None if fields[k] in (None, "") else float(fields[k])
                if k != "gain_db" and fields[k] is not None and not 0 <= fields[k] <= dur + 0.01:
                    raise ValueError(f"{k} must be between 0 and the song's length ({dur:.1f} s)")
        m = {k: fields.get(k, song[k]) for k in ("cue_in", "segue", "cue_out")}
        if m["cue_in"] is not None and m["cue_out"] is not None and m["cue_in"] >= m["cue_out"]:
            raise ValueError("cue in must be before cue out")
        if m["segue"] is not None and m["cue_out"] is not None and m["segue"] > m["cue_out"]:
            raise ValueError("segue must be at or before cue out")
        if any(k in fields for k in ("cue_in", "intro", "segue", "cue_out")):
            fields["markers_locked"] = 1
        if "category" in fields:
            self.ensure_category(fields["category"])
            fields["category_locked"] = 1
        if "enabled" in fields:
            fields["enabled"] = 1 if fields["enabled"] else 0
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.db.x(f"UPDATE songs SET {sets} WHERE id = ?", (*fields.values(), song_id))
        return self.get(song_id)

    def reanalyze(self, song_id: int, keep_markers: bool = False) -> dict:
        song = self.get(song_id)
        if not song:
            raise KeyError("no such song")
        if not keep_markers:
            self.db.x("UPDATE songs SET markers_locked = 0 WHERE id = ?", (song_id,))
        self.add_or_update(song["path"])
        return self.get(song_id)

    def stats(self) -> dict:
        r = self.db.one("SELECT COUNT(*) AS songs, SUM(enabled AND NOT missing) AS playable, SUM(missing) AS missing, "
                        "SUM(error IS NOT NULL) AS errors, SUM(duration) AS seconds FROM songs")
        return {**{k: (v or 0) for k, v in r.items()}, **self.state}
