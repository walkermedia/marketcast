"""HTTP: web UI, listen stream, and the JSON API.

Roles (accounts are separate from marketcast's): viewer sees everything and can
listen; operator also runs playout and edits the log live; editor also manages the
library, logs, scheduler and settings; admin also manages users.

GET  /health                      200 / 503 with reasons
GET  /listen.mp3                  the program output (viewer)
GET  /api/session                 who's signed in
GET  /api/status                  playout, output, stream, processing, library and the next items
GET  /api/history?n=50            recently aired
GET  /api/log?day=YYYY-MM-DD      a day's log            GET /api/days?start=YYYY-MM-DD
GET  /api/library?q=&category=&offset=&limit=           GET /api/song?id=  (with envelope)
GET  /api/song/audio?id=          the file (Range supported), for previews
GET  /api/categories | /api/clocks | /api/grid | /api/settings | /api/users
GET  /api/plays?from=&to=&q=&format=csv|json            as-played (station dates)
GET  /api/report?from=&to=        totals by song, artist and category
POST /api/login | logout | setup | password | users
POST /api/control                 {"action": next|play|stop|stop_after|mode, ...}       (operator)
POST /api/log/insert              {"after_id"|"day", "item": {...}}  item.type song|category|note|stop|cue
POST /api/log/move | delete | update | play_now                                      (operator)
POST /api/log/import?day=&dry_run=1   raw GSelector log file as the body               (editor)
POST /api/log/generate            {"day"}  schedule a day from the categories          (editor)
POST /api/log/clear               {"day"}  empty a day's waiting items                 (editor)
POST /api/song/update | reanalyze, /api/library/rescan | bulk                        (editor)
POST /api/library/upload?category=&name=&replace=1   raw audio file as the body       (editor)
GET  /api/library/upload_info   can onair write to the music folder?
POST /api/categories/save | delete, /api/clocks/save | delete, /api/grid/save        (editor)
POST /api/settings                {"settings": {...}}                                  (editor)
Cookie-authenticated POSTs must carry X-Requested-With: onair (CSRF).
"""
from __future__ import annotations

import csv
import hmac
import io
import json
import logging
import os
import posixpath
import queue
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from marketcast.auth import ROLES, AuthError, UserStore, allowed

log = logging.getLogger("onair.api")
UI_DIR = os.path.join(os.path.dirname(__file__), "ui")
COOKIE = "onair_session"
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon", ".mp3": "audio/mpeg",
        ".flac": "audio/flac", ".wav": "audio/wav", ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg",
        ".opus": "audio/ogg", ".aif": "audio/aiff", ".aiff": "audio/aiff", ".wma": "audio/x-ms-wma", ".mp2": "audio/mpeg"}
DAY_RX = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _day(v: str | None, st) -> str:
    v = (v or "").strip()
    if not v:
        return st.logs.today()
    if not DAY_RX.match(v):
        raise ValueError("day must be YYYY-MM-DD")
    return v


def _masked(s: dict) -> dict:
    """Settings for the browser: secrets replaced by ******** (sent back unchanged, they're kept)."""
    for c in s.get("cues") or []:
        if c.get("token"):
            c["token"] = "********"
    if (s.get("icecast") or {}).get("password"):
        s["icecast"]["password"] = "********"
    return s


def make_handler(st, users: UserStore, token: str | None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "onair"
        _who = None
        _cookie_out = None

        def log_message(self, fmt, *args):
            log.debug("http %s - %s", self.address_string(), fmt % args)

        # ------------------------------------------------------------ plumbing
        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            if self._cookie_out:
                self.send_header("Set-Cookie", self._cookie_out)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj, default=str, separators=(",", ":")).encode(), "application/json",
                       {"Cache-Control": "no-store"})

        def _err(self, code: int, msg: str):
            return self._json(code, {"error": msg})

        def _q(self) -> dict:
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            return {k: v[0] for k, v in q.items()}

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 4 * 1024 * 1024:
                raise ValueError("request too large")
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            return data

        def _cookie(self, value: str, max_age: int) -> str:
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else ""
            return f"{COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}{secure}"

        def _user(self) -> dict | None:
            if self._who is not None:
                return self._who or None
            who = {}
            auth = self.headers.get("Authorization", "")
            if token and auth.startswith("Bearer ") and hmac.compare_digest(auth[7:], token):
                who = {"username": "api-key", "role": "operator", "_bearer": True}
            else:
                raw = ""
                for part in self.headers.get("Cookie", "").split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == COOKIE:
                        raw = v
                u = users.verify(raw)
                if u:
                    who = u
                    if u["_exp"] - time.time() < 6 * 3600:
                        self._cookie_out = self._cookie(users.issue(u), 12 * 3600)
            self._who = who
            return who or None

        def _need(self, role: str) -> bool:
            u = self._user()
            if not u:
                self._err(401, "sign in required")
                return False
            if not allowed(u, role):
                self._err(403, f"needs the {role} role (you are {u['role']})")
                return False
            return True

        def _by(self) -> str:
            u = self._user()
            return u["username"] if u else "?"

        def _static(self, rel: str):
            rel = posixpath.normpath(urllib.parse.unquote(rel)).lstrip("/")
            if rel.startswith("..") or "\\" in rel:
                return self._send(400, b"bad path", "text/plain")
            try:
                with open(os.path.join(UI_DIR, *rel.split("/")), "rb") as f:
                    body = f.read()
            except (FileNotFoundError, IsADirectoryError, PermissionError, NotADirectoryError):
                return self._send(404, b"not found", "text/plain")
            self._send(200, body, MIME.get(os.path.splitext(rel)[1].lower(), "application/octet-stream"),
                       {"Cache-Control": "no-cache"})

        # ------------------------------------------------------------ GET
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            try:
                return self._get(path)
            except (ValueError, KeyError) as e:
                return self._err(400, str(e).strip("'"))
            except (BrokenPipeError, ConnectionResetError):
                return None

        def _get(self, path: str):
            if path == "/health":
                ok, problems = st.healthy()
                return self._json(200 if ok else 503, {"ok": ok, "problems": problems})
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path.startswith("/ui/"):
                return self._static(path[4:])
            if path == "/api/session":
                u = self._user()
                return self._json(200, {"user": {"username": u["username"], "role": u["role"]} if u else None,
                                        "roles": list(ROLES), "setup_required": not users.has_users(),
                                        "station": st.db.settings().get("station_name")})
            if not path.startswith("/api/") and path != "/listen.mp3":
                return self._send(404, b"not found", "text/plain")
            if path == "/api/users":
                return self._json(200, {"users": users.list()}) if self._need("admin") else None
            if not self._need("viewer"):
                return None
            q = self._q()
            if path == "/listen.mp3":
                return self._listen()
            if path == "/api/status":
                return self._json(200, self._status(int(q.get("n", 40))))
            if path == "/api/history":
                n = max(1, min(500, int(q.get("n", 50))))
                return self._json(200, {"plays": st.db.q("SELECT * FROM plays ORDER BY started DESC LIMIT ?", (n,))})
            if path == "/api/log":
                day = _day(q.get("day"), st)
                return self._json(200, {"day": day, "info": st.db.one("SELECT * FROM days WHERE day = ?", (day,)),
                                        "items": st.logs.items(day), "version": st.logs.version,
                                        "pointer": st.player.pointer["id"] if st.player.pointer else None,
                                        "import": st.importer.last.get(day)})
            if path == "/api/days":
                return self._json(200, {"days": st.logs.days(q.get("start") or None, int(q.get("n", 14))),
                                        "today": st.logs.today()})
            if path == "/api/library/upload_info":
                return self._json(200, st.library.upload_info())
            if path == "/api/library":
                return self._json(200, {**st.library.search(q.get("q", ""), q.get("category") or None,
                                                            max(1, min(500, int(q.get("limit", 100)))),
                                                            max(0, int(q.get("offset", 0)))),
                                        "stats": st.library.stats()})
            if path == "/api/song":
                s = st.library.get(int(q["id"]))
                if not s:
                    return self._err(404, "no such song")
                s["envelope"] = list(s["envelope"] or b"")
                s["plays"] = st.db.q("SELECT started, seconds, ended_by FROM plays WHERE song_id = ? "
                                     "ORDER BY started DESC LIMIT 20", (s["id"],))
                return self._json(200, s)
            if path == "/api/song/audio":
                return self._song_audio(int(q["id"]))
            if path == "/api/categories":
                return self._json(200, {"categories": st.scheduler.categories()})
            if path == "/api/clocks":
                return self._json(200, {"clocks": st.scheduler.clocks(), "grid": st.scheduler.grid(),
                                        "builtin": st.scheduler.builtin_clock()})
            if path == "/api/grid":
                return self._json(200, {"grid": st.scheduler.grid()})
            if path == "/api/settings":
                return self._json(200, {"settings": _masked(st.db.settings())})
            if path == "/api/plays":
                return self._plays(q)
            if path == "/api/report":
                return self._report(q)
            return self._send(404, b"not found", "text/plain")

        def _status(self, n: int) -> dict:
            p = st.player.status()
            p["upcoming"] = st.player.upcoming(n)
            p["output"] = st.output.status() if st.output else None
            p["library"] = st.library.stats()
            p["listeners"] = st.monitor.count
            p["stream"] = st.icecast.status() if st.icecast else {"on": False}
            proc = st.player.processor or (st.icecast.processor if st.icecast else None)
            p["processing"] = dict(proc.meter) if proc else None
            p["today"] = st.logs.today()
            p["day"] = st.db.one("SELECT * FROM days WHERE day = ?", (p["today"],))
            p["station"] = st.db.settings().get("station_name")
            p["timezone"] = st.db.settings().get("timezone")
            p["recent"] = st.db.q("SELECT id, started, seconds, title, artist, category, ended_by FROM plays "
                                  "ORDER BY started DESC LIMIT 8")
            return p

        def _listen(self):
            qu = st.monitor.subscribe()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                while True:
                    try:
                        chunk = qu.get(timeout=5)
                    except queue.Empty:
                        continue
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                st.monitor.unsubscribe(qu)

        def _song_audio(self, sid: int):
            s = st.library.get(sid)
            if not s:
                return self._err(404, "no such song")
            full = st.library.abspath(s["path"])
            size = os.path.getsize(full)
            start, end = 0, size - 1
            m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            code = 200
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)) if m.group(2) else size - 1, size - 1)
                else:
                    start = max(0, size - int(m.group(2)))
                code = 206
            length = max(0, end - start + 1)
            self.send_response(code)
            self.send_header("Content-Type", MIME.get(os.path.splitext(full)[1].lower(), "application/octet-stream"))
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "private, max-age=300")
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return None
            with open(full, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            return None

        def _plays_rows(self, q: dict) -> list[dict]:
            today = st.logs.today()
            frm = _day(q.get("from") or today, st)
            to = _day(q.get("to") or frm, st)
            where, args = ["local_day >= ? AND local_day <= ?"], [frm, to]
            if q.get("q"):
                where.append("(title LIKE ? OR artist LIKE ? OR album LIKE ?)")
                args += [f"%{q['q']}%"] * 3
            if q.get("category"):
                where.append("category = ?")
                args.append(q["category"])
            if q.get("min_s"):
                where.append("COALESCE(seconds, 0) >= ?")
                args.append(float(q["min_s"]))
            return st.db.q(f"SELECT * FROM plays WHERE {' AND '.join(where)} ORDER BY started", args)

        def _plays(self, q: dict):
            rows = self._plays_rows(q)
            if q.get("format") == "csv":
                buf = io.StringIO()
                cols = ["local_day", "local_time", "seconds", "length", "title", "artist", "album", "label", "isrc",
                        "composer", "year", "category", "ext_id", "source", "ended_by", "path"]
                head = ["Date", "Time", "Seconds aired", "Length", "Title", "Artist", "Album", "Label", "ISRC",
                        "Composer", "Year", "Category", "Song ID", "Source", "Ended by", "File"]
                if q.get("style") == "soundexchange":
                    cols = ["artist", "title", "isrc", "album", "label", "local_day", "local_time", "seconds"]
                    head = ["Featured Artist", "Sound Recording Title", "ISRC", "Album Title", "Marketing Label",
                            "Date of Performance", "Time of Performance", "Duration (s)"]
                w = csv.writer(buf)
                w.writerow(head)
                for r in rows:
                    w.writerow([r.get(c) if r.get(c) is not None else "" for c in cols])
                name = f"as-played_{q.get('from') or st.logs.today()}_{q.get('to') or q.get('from') or ''}.csv"
                return self._send(200, buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})
            return self._json(200, {"plays": rows})

        def _report(self, q: dict):
            rows = [r for r in self._plays_rows(q) if (r.get("seconds") or 0) >= 30]
            by_song, by_artist, by_cat = {}, {}, {}
            for r in rows:
                k = (r["artist"], r["title"])
                by_song.setdefault(k, {"artist": r["artist"], "title": r["title"], "isrc": r["isrc"], "plays": 0,
                                       "category": r["category"]})["plays"] += 1
                by_artist[r["artist"] or "?"] = by_artist.get(r["artist"] or "?", 0) + 1
                by_cat[r["category"] or "?"] = by_cat.get(r["category"] or "?", 0) + 1
            return self._json(200, {
                "plays": len(rows), "hours": round(sum(r.get("seconds") or 0 for r in rows) / 3600, 2),
                "songs": sorted(by_song.values(), key=lambda x: -x["plays"])[:200],
                "artists": sorted(({"artist": a, "plays": n} for a, n in by_artist.items()), key=lambda x: -x["plays"])[:100],
                "categories": sorted(({"category": c, "plays": n} for c, n in by_cat.items()), key=lambda x: -x["plays"])})

        # ------------------------------------------------------------ POST
        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            if "Bearer " not in self.headers.get("Authorization", "") and self.headers.get("X-Requested-With") != "onair":
                return self._err(403, "missing X-Requested-With: onair header")
            try:
                if path == "/api/log/import":
                    return self._import() if self._need("editor") else None
                if path == "/api/library/upload":
                    return self._upload() if self._need("editor") else self._drain()
                body = self._body()
                if path in ("/api/login", "/api/logout", "/api/setup", "/api/password", "/api/users"):
                    return self._account(path, body)
                return self._post(path, body)
            except AuthError as e:
                return self._err(400, str(e))
            except KeyError as e:
                return self._err(404, str(e).strip("'\""))
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self._err(400, str(e))

        def _post(self, path: str, b: dict):
            p = st.player
            if path == "/api/control":
                if not self._need("operator"):
                    return None
                a = b.get("action")
                if a == "mode":
                    p.set_mode(b.get("mode"))
                elif a in ("next", "play", "stop"):
                    p.request(a, by=self._by())
                elif a == "stop_after":
                    p.request("stop_after", on=bool(b.get("on", True)))
                else:
                    raise ValueError("action must be next, play, stop, stop_after or mode")
                log.info("control %s by %s", a, self._by())
                return self._json(200, {"ok": True})
            if path.startswith("/api/log/"):
                return self._log_op(path[9:], b)
            if path.startswith("/api/song/") or path.startswith("/api/library/"):
                if not self._need("editor"):
                    return None
                if path == "/api/song/update":
                    return self._json(200, st.library.update(int(b["id"]), b.get("changes") or {}))
                if path == "/api/song/reanalyze":
                    return self._json(200, st.library.reanalyze(int(b["id"]), bool(b.get("keep_markers"))))
                if path == "/api/library/rescan":
                    st.library.rescan()
                    return self._json(202, {"ok": True})
                if path == "/api/library/bulk":
                    ids = [int(i) for i in b.get("ids") or []][:5000]
                    ch = {k: b[k] for k in ("category", "enabled") if k in b}
                    for i in ids:
                        st.library.update(i, ch)
                    return self._json(200, {"updated": len(ids)})
            if path.startswith(("/api/categories/", "/api/clocks/", "/api/grid/")):
                if not self._need("editor"):
                    return None
                sch = st.scheduler
                if path == "/api/categories/save":
                    sch.save_category(b.get("category") or {}, b.get("old_name"))
                elif path == "/api/categories/delete":
                    sch.delete_category(b.get("name", ""))
                elif path == "/api/clocks/save":
                    sch.save_clock(b.get("name", ""), b.get("slots") or [], b.get("old_name"))
                elif path == "/api/clocks/delete":
                    sch.delete_clock(b.get("name", ""))
                elif path == "/api/grid/save":
                    sch.save_grid(b.get("grid") or [])
                else:
                    return self._send(404, b"not found", "text/plain")
                log.info("%s by %s", path, self._by())
                return self._json(200, {"categories": sch.categories(), "clocks": sch.clocks(), "grid": sch.grid()})
            if path == "/api/settings":
                if not self._need("editor"):
                    return None
                return self._settings(b.get("settings") or {})
            return self._send(404, b"not found", "text/plain")

        def _settings(self, new: dict):
            before = st.db.settings()
            if "timezone" in new:
                try:
                    ZoneInfo(str(new["timezone"]))
                except (ZoneInfoNotFoundError, ValueError):
                    raise ValueError(f"unknown time zone {new['timezone']!r} (use a name like America/New_York)") from None
            o = new.get("output") or {}
            if "packet_ms" in o and float(o["packet_ms"]) not in (0.25, 0.125, 1.0, 2.0, 4.0, 5.0):
                raise ValueError("packet time must be 0.25, 1, 2, 4 or 5 ms")
            if "bits" in o and int(o["bits"]) not in (16, 24):
                raise ValueError("bits must be 16 or 24")
            if "channel" in o and not 1 <= int(o["channel"] or 0) <= 32767 and not (o.get("address") or
                                                                                   before["output"].get("address")):
                raise ValueError("Livewire channel must be 1-32767")
            hr = new.get("hours") or {}
            if hr:
                from .logs import parse_mmss
                a = parse_mmss(hr.get("start", before["hours"]["start"]))
                b = parse_mmss(hr.get("end", before["hours"]["end"]))
                if b - a < 300:
                    raise ValueError("the hour's music must end at least 5 minutes after it starts")
                if not 0 <= float(hr.get("max_stretch_pct", 4)) <= 10:
                    raise ValueError("time scaling can be at most 10%")
            if "mode" in new and new["mode"] not in ("auto", "manual"):
                raise ValueError("mode must be auto or manual")
            for c in new.get("cues") or []:
                if c.get("token") == "********":           # unchanged secret
                    old = next((x for x in before.get("cues") or [] if x.get("target") == c.get("target")), {})
                    c["token"] = old.get("token", "")
                if c.get("kind") not in ("http", "udp"):
                    raise ValueError("cue kind must be http or udp")
            ic = new.get("icecast")
            if ic is not None:
                if ic.get("password") == "********":       # unchanged secret
                    ic["password"] = before["icecast"].get("password", "")
                from .icecast import validate
                validate({**before["icecast"], **ic})
            pr = new.get("processing") or {}
            if pr:
                from .processing import PRESETS
                if pr.get("preset", "medium") not in PRESETS:
                    raise ValueError("processing preset must be light, medium or heavy")
                if pr.get("apply_to", "stream") not in ("stream", "all"):
                    raise ValueError("processing applies to the stream only, or to everything")
                if not -6 <= float(pr.get("ceiling_db", -1)) <= 0:
                    raise ValueError("the limiter ceiling must be between -6 and 0 dBFS")
                if not -6 <= float(pr.get("bass_db", 0)) <= 9:
                    raise ValueError("bass must be between -6 and +9 dB")
                if not -30 <= float(pr.get("target_db", -18)) <= -8:
                    raise ValueError("the AGC target must be between -30 and -8 dBFS")
                if not 0 <= float(pr.get("highpass_hz", 40)) <= 150:
                    raise ValueError("the rumble filter must be 0 (off) to 150 Hz")
            if (new.get("gselector") or {}).get("fixed_columns"):
                from .gselector import _parse_fixed
                _parse_fixed("x", new["gselector"]["fixed_columns"])
            after = st.db.save_settings(new)
            applied = st.settings_changed(before, after)
            log.info("settings saved by %s%s", self._by(), f" (restarted {', '.join(applied)})" if applied else "")
            return self._json(200, {"settings": _masked(after), "applied": applied})

        def _log_op(self, op: str, b: dict):
            L = st.logs
            if op in ("generate", "clear"):
                if not self._need("editor"):
                    return None
                day = _day(b.get("day"), st)
                if op == "generate":
                    if not st.db.one("SELECT 1 FROM songs WHERE enabled = 1 AND missing = 0 AND duration > 0"):
                        raise ValueError("the library has no playable songs yet")
                    res = st.scheduler.generate_day(day, self._by())
                else:
                    res = L.replace_day(day, [], "manual", self._by())
                log.info("log %s %s by %s", op, day, self._by())
                return self._json(200, res)
            if not self._need("operator"):
                return None
            if op == "insert":
                spec = dict(b.get("item") or {})
                if spec.get("type") == "category":
                    pick = st.scheduler.pick_now(spec.get("category", ""))
                    if not pick:
                        raise ValueError(f"no playable songs in {spec.get('category')!r}")
                    spec = {"type": "song", "song_id": pick["id"], "category": spec["category"]}
                if spec.get("type") == "song":
                    s = st.library.get(int(spec.get("song_id") or 0))
                    if not s:
                        raise KeyError("no such song")
                    spec.update(title=s["title"], artist=s["artist"], ext_id=s["ext_id"],
                                category=spec.get("category") or s["category"])
                spec["data"] = {**(spec.get("data") or {}), "added_by": self._by()}
                after = b.get("after_id")
                if after == "now":
                    after = st.player.pointer["id"] if st.player.pointer else None
                it = L.insert(spec, int(after) if after else None, b.get("day"))
                log.info("log: %s inserted %s", self._by(), it.get("title") or it["type"])
                return self._json(200, it)
            if op == "move":
                after = b.get("after_id")
                if after == "now":
                    after = st.player.pointer["id"] if st.player.pointer else None
                return self._json(200, L.move(int(b["id"]), int(after) if after else None, b.get("day")))
            if op == "delete":
                L.delete(int(b["id"]))
                return self._json(200, {"ok": True})
            if op == "update":
                return self._json(200, L.update(int(b["id"]), b.get("changes") or {}))
            if op == "play_now":
                it = L.get(int(b["id"]))
                if not it or it["state"] != "pending":
                    raise ValueError("that item isn't waiting to play")
                ptr = st.player.pointer
                if ptr and ptr["id"] != it["id"]:
                    L.move(it["id"], ptr["id"])
                if it.get("song_id"):                         # decode first, so it starts the moment it's asked
                    with st.player.lock:
                        st.player._want_song(it["song_id"])
                    if st.player.cache.get(it["song_id"]) is None:
                        st.player.decode_now(it["song_id"])
                st.player.request("next", by=self._by())
                log.info("play now: %s by %s", it.get("title"), self._by())
                return self._json(200, {"ok": True})
            return self._send(404, b"not found", "text/plain")

        def _drain(self, already: int = 0):
            """Read and discard what's left of a request body we refused, so the client sees our answer."""
            left = min(int(self.headers.get("Content-Length", "0") or 0), 4 * 1024 ** 3) - already
            while left > 0:
                chunk = self.rfile.read(min(left, 1 << 20))
                if not chunk:
                    break
                left -= len(chunk)

        def _upload(self):
            q = self._q()
            if "Content-Length" not in self.headers:
                return self._err(411, "send the file with a Content-Length")
            length = int(self.headers["Content-Length"])

            class Counted:
                n = 0

                def read(_, k):
                    b = self.rfile.read(k)
                    Counted.n += len(b)
                    return b
            try:
                res = st.library.save_upload(q.get("category", ""), q.get("name", ""), Counted(), length,
                                             replace=q.get("replace") in ("1", "true"))
            except FileExistsError as e:
                self._drain(Counted.n)
                return self._err(409, str(e))
            except PermissionError as e:
                self._drain(Counted.n)
                return self._err(403, str(e))
            except ValueError as e:
                if "part-way" not in str(e):
                    self._drain(Counted.n)
                return self._err(400, str(e))
            log.info("upload %s by %s", res["path"], self._by())
            return self._json(200, res)

        def _import(self):
            q = self._q()
            day = _day(q.get("day"), st)
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 20 * 1024 * 1024:
                raise ValueError("send the log file as the request body (up to 20 MB)")
            from .gselector import read_text
            text = read_text(self.rfile.read(length))
            res = st.importer.import_text(text, day, self._by(), q.get("name") or "upload",
                                          dry_run=q.get("dry_run") in ("1", "true"))
            return self._json(200, res)

        # ------------------------------------------------------------ accounts
        def _account(self, path: str, body: dict):
            client = self.client_address[0]
            if path == "/api/login":
                try:
                    u = users.authenticate(body.get("username", ""), body.get("password", ""), client)
                except AuthError as e:
                    return self._err(401, str(e))
                self._cookie_out = self._cookie(users.issue(u), 12 * 3600)
                log.info("sign-in: %s (%s) from %s", u["username"], u["role"], client)
                return self._json(200, {"user": {"username": u["username"], "role": u["role"]}})
            if path == "/api/logout":
                if body.get("everywhere") and self._user() and not self._user().get("_bearer"):
                    users.revoke(self._user()["username"])
                self._cookie_out = self._cookie("", 0)
                return self._json(200, {"ok": True})
            if path == "/api/setup":
                if users.has_users():
                    return self._err(409, "already set up; sign in instead")
                if not users.setup_code or not hmac.compare_digest(str(body.get("code", "")).strip(), users.setup_code):
                    users._fails.setdefault(f"setup|{client}", []).append(time.time())
                    if users._throttled(f"setup|{client}") > 0:
                        return self._err(429, "too many wrong codes; wait 5 minutes")
                    return self._err(403, "wrong setup code (it is in the server log)")
                u = users.add(body.get("username", ""), body.get("password", ""), "admin")
                u = users.authenticate(u["username"], body.get("password", ""), client)
                self._cookie_out = self._cookie(users.issue(u), 12 * 3600)
                log.warning("first admin account created: %s (from %s)", u["username"], client)
                return self._json(201, {"user": {"username": u["username"], "role": u["role"]}})
            if path == "/api/password":
                me = self._user()
                if not me or me.get("_bearer"):
                    return self._err(401, "sign in required")
                users.authenticate(me["username"], body.get("current", ""), client)
                u = users.update(me["username"], password=body.get("new", ""))
                self._cookie_out = self._cookie(users.issue(u), 12 * 3600)
                return self._json(200, {"ok": True})
            if not self._need("admin"):
                return None
            act, name = body.get("action"), body.get("username", "")
            if act == "add":
                users.add(name, body.get("password", ""), body.get("role", "viewer"))
            elif act == "update":
                users.update(name, role=body.get("role"), password=body.get("password") or None)
            elif act == "remove":
                if name.lower() == self._by().lower():
                    return self._err(400, "you can't remove yourself")
                users.remove(name)
            elif act == "revoke":
                users.revoke(name)
            else:
                return self._err(400, "action must be add, update, remove or revoke")
            log.info("users: %s %s by %s", act, name, self._by())
            return self._json(200, {"users": users.list()})

    return Handler


def start_http(st, host: str, port: int) -> ThreadingHTTPServer:
    users = UserStore(os.path.join(st.data_dir, "users.json"))
    if users.setup_code:
        log.warning("No user accounts yet. Open the web UI and create the first admin with setup code %s "
                    "(or: python -m onair users add <name> --role admin)", users.setup_code)
    srv = ThreadingHTTPServer((host, port), make_handler(st, users, os.environ.get("API_TOKEN") or None))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True, name="http").start()
    log.info("web UI on http://%s:%d/", "localhost" if host in ("", "0.0.0.0") else host, port)
    return srv
