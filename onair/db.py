"""SQLite store: library, categories, scheduler, day logs, as-played and settings.

One connection shared by every thread behind a lock (SQLite in WAL mode; the work
here is small and quick, so one writer at a time is plenty).
"""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS songs (
  id INTEGER PRIMARY KEY,
  path TEXT UNIQUE NOT NULL,          -- relative to the music folder, forward slashes
  mtime REAL, size INTEGER,
  title TEXT, artist TEXT, album TEXT, year TEXT, genre TEXT,
  label TEXT, isrc TEXT, composer TEXT,
  ext_id TEXT,                        -- the scheduler's ID (GSelector song/cut number)
  category TEXT,
  category_locked INTEGER DEFAULT 0,  -- set by hand: a rescan won't move it by folder
  duration REAL,
  cue_in REAL DEFAULT 0, intro REAL DEFAULT 0, segue REAL, cue_out REAL,
  markers_locked INTEGER DEFAULT 0,   -- markers set by hand: re-analysis keeps them
  gain_db REAL DEFAULT 0, loudness_db REAL, peak_db REAL,
  envelope BLOB,                      -- level every 100 ms, for the marker editor
  enabled INTEGER DEFAULT 1,
  missing INTEGER DEFAULT 0,          -- file gone from disk
  analyzed INTEGER DEFAULT 0,
  error TEXT,
  added REAL
);
CREATE INDEX IF NOT EXISTS songs_cat ON songs(category);
CREATE INDEX IF NOT EXISTS songs_ext ON songs(ext_id);
CREATE TABLE IF NOT EXISTS categories (
  name TEXT PRIMARY KEY,
  color TEXT,
  kind TEXT DEFAULT 'music',          -- music | imaging (IDs, liners, sweepers)
  artist_sep_min REAL DEFAULT 60,
  title_sep_min REAL DEFAULT 180,
  notes TEXT
);
CREATE TABLE IF NOT EXISTS clocks (
  name TEXT PRIMARY KEY,
  slots TEXT NOT NULL                 -- JSON list
);
CREATE TABLE IF NOT EXISTS grid (
  dow INTEGER, hour INTEGER, clock TEXT,  -- dow 0 = Monday
  PRIMARY KEY (dow, hour)
);
CREATE TABLE IF NOT EXISTS days (
  day TEXT PRIMARY KEY,               -- YYYY-MM-DD, station time
  source TEXT,                        -- gselector | auto | manual
  source_file TEXT, source_mtime REAL,
  created REAL, created_by TEXT
);
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY,
  day TEXT NOT NULL,
  pos INTEGER NOT NULL,
  type TEXT NOT NULL,                 -- song | audio | note | stop | cue
  song_id INTEGER,
  category TEXT,                      -- category the song was picked from
  title TEXT, artist TEXT, ext_id TEXT,
  sched REAL,                         -- scheduled start, seconds after midnight
  timing TEXT,                        -- '' | soft | hard
  length REAL,                        -- expected length (s) for an item with no song
  state TEXT DEFAULT 'pending',       -- pending | playing | played | skipped
  aired REAL,                         -- unix time it went to air
  data TEXT                           -- JSON: cue action, raw import line, notes
);
CREATE INDEX IF NOT EXISTS items_day ON items(day, pos);
CREATE TABLE IF NOT EXISTS plays (
  id INTEGER PRIMARY KEY,
  started REAL NOT NULL,              -- unix time
  local_day TEXT, local_time TEXT,    -- station time, for reports
  ended REAL, seconds REAL,           -- how long it was on air
  length REAL,                        -- its full length
  ended_by TEXT,                      -- complete | segue | skip | hard-time | stop | restart
  song_id INTEGER, item_id INTEGER, type TEXT,
  title TEXT, artist TEXT, album TEXT, label TEXT, isrc TEXT, composer TEXT, year TEXT,
  category TEXT, ext_id TEXT, path TEXT,
  source TEXT                         -- gselector | auto | manual | fill
);
CREATE INDEX IF NOT EXISTS plays_started ON plays(started);
CREATE INDEX IF NOT EXISTS plays_song ON plays(song_id, started);
CREATE TABLE IF NOT EXISTS settings (
  k TEXT PRIMARY KEY, v TEXT
);
"""

ID_FROM_FILENAME = r"^([A-Za-z]{0,3}\d{3,}[A-Za-z0-9]*)(?=[\s_.-]|$)"
OLD_ID_FROM_FILENAME = (r"^([A-Za-z]?\d{4,})(?=[\s_.-]|$)",)

DEFAULT_SETTINGS = {
    "station_name": "On Air",
    "timezone": os.environ.get("TZ") or "America/New_York",
    "mode": "auto",                    # auto | manual (stop after each item)
    "autostart": True,                 # start playing when the server starts
    "cues": [],                        # [{"action": "break", "kind": "http"|"udp", "target", "message", "token"}]
    "fill": "auto",                    # when no log: auto (schedule from categories) | silence
    "level_songs": True,               # even out loudness using the analysis
    "target_db": -16.0,                # loudness the analysis levels songs to
    "max_overlap_s": 8.0,              # longest an outgoing song keeps playing under the next
    "overlap_fade_s": 2.0,             # how it fades when cut short
    "hard_fade_s": 2.0,                # fade of whatever is playing when a hard-timed item starts
    "hours": {                         # hour format: music only between two marks, timed to land exactly
        "on": False,
        "start": "06:00",              # first song starts here (after news)
        "end": "59:50",                # last song ends here (before the legal ID)
        "max_stretch_pct": 4.0,        # songs may play up to this much faster or slower (same pitch)
        "fade_s": 0.5,                 # fade of anything still playing at the end mark
        "fill": True,                  # a short hour gets songs not played today, to land on the end mark
    },
    "default_artist_sep_min": 60,
    "default_title_sep_min": 180,
    "output": {
        "livewire": True,
        "channel": 4001,               # Livewire channel number (or set address)
        "address": "",                 # optional multicast/unicast address instead of a channel
        "port": 5004,
        "interface": "0.0.0.0",        # this server's IP on the Livewire network
        "packet_ms": 1.0,              # 0.25 (Livestream) | 1 (AES67) | 5 (standard)
        "bits": 24,                    # 24 (L24) | 16 (L16)
        "ttl": 15,
        "dscp": 34,                    # AF41, the usual audio marking
        "clock": "system",             # system | follow
        "follow_channel": 0,           # a Livewire channel to take the plant clock from
        "follow_address": "",
        "sap": False,                  # announce as an AES67 stream (SAP/SDP)
        "level_db": 0.0,
    },
    "icecast": {                       # the program as a stream to an Icecast server (onair.icecast)
        "on": False,
        "host": "",                    # the Icecast server's name or address
        "port": 8000,
        "mount": "/onair",
        "user": "source",
        "password": "",
        "tls": False,                  # https to the server
        "format": "mp3",               # mp3 | aac | opus
        "bitrate": 128,                # kbps
        "name": "",                    # stream name (default: the station name)
        "description": "",
        "genre": "",
        "url": "",
        "public": False,               # list it in the server's public directory
        "metadata": True,              # send "Artist - Title" as songs change (mp3, aac)
    },
    "processing": {                    # basic audio processing (onair.processing)
        "on": False,
        "apply_to": "stream",          # stream (Icecast only) | all (Livewire, listen-in and stream)
        "preset": "medium",            # light | medium | heavy
        "agc": True,                   # ride levels slowly toward the target
        "target_db": -18.0,            # AGC target, dBFS RMS
        "ceiling_db": -1.0,            # limiter: peaks never above this
        "bass_db": 0.0,                # low-shelf boost/cut at 120 Hz, -6..+9 dB
        "highpass_hz": 40,             # rumble filter (0 = off)
    },
    "gselector": {
        "folder": "/logs",             # where GSelector drops log exports
        "pattern": "*{YYYY}{MM}{DD}*",  # file name for a day; tokens {YYYY} {YY} {MM} {DD}
        "auto_import": True,
        "format": "auto",              # auto | delimited | fixed | xml
        "fixed_columns": "time:0-8, id:9-17, title:18-48, artist:49-79, length:80-86",
        "delimited_columns": "time, id, title, artist, length",   # when the file has no header row
        "unmatched": "skip",           # a log song not in the library: skip | fill (pick from its category)
        "match": "id_then_title",      # id_then_title | id | title
        "soft_hours": True,            # first item of each hour is a soft-timed start
    },
    # song ID from the file name: "12345 Artist - Title", or a WideOrbit-style cart "DA1127 Artist - Title"
    "id_from_filename": ID_FROM_FILENAME,
}


def deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


class DB:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        self.path = path
        self.lock = threading.RLock()
        self.con = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA synchronous=NORMAL")
        self.con.executescript(SCHEMA)
        self._settings = None

    # ------------------------------------------------------------ queries
    def q(self, sql: str, args=()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def one(self, sql: str, args=()) -> dict | None:
        with self.lock:
            r = self.con.execute(sql, args).fetchone()
            return dict(r) if r else None

    def x(self, sql: str, args=()) -> int:
        """Execute; returns lastrowid (inserts) or rowcount."""
        with self.lock:
            cur = self.con.execute(sql, args)
            return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount

    def tx(self):
        """with db.tx(): ... (one transaction, holding the lock)."""
        db = self

        class _Tx:
            def __enter__(self):
                db.lock.acquire()
                db.con.execute("BEGIN IMMEDIATE")
                return db

            def __exit__(self, et, ev, tb):
                try:
                    db.con.execute("ROLLBACK" if et else "COMMIT")
                finally:
                    db.lock.release()
                return False
        return _Tx()

    # ------------------------------------------------------------ settings
    def settings(self) -> dict:
        with self.lock:
            if self._settings is None:
                stored = {r["k"]: json.loads(r["v"]) for r in self.q("SELECT k, v FROM settings")}
                self._settings = deep_merge(DEFAULT_SETTINGS, stored)
                if self._settings.get("id_from_filename") in OLD_ID_FROM_FILENAME:
                    self._settings["id_from_filename"] = ID_FROM_FILENAME     # an untouched old default
            return copy.deepcopy(self._settings)

    def save_settings(self, new: dict) -> dict:
        merged = deep_merge(self.settings(), new)
        with self.tx():
            for k, v in merged.items():
                if k in DEFAULT_SETTINGS:
                    self.con.execute("INSERT OR REPLACE INTO settings (k, v) VALUES (?, ?)", (k, json.dumps(v)))
        with self.lock:
            self._settings = None
        return self.settings()
