"""HTTP: web UI, HLS output, status/health, cue and config APIs.

GET  /                         web UI (status, clocks, schedule, markets, inputs, output, YAML)
GET  /hls/<market>/index.m3u8  HLS (point the 5950 here)
GET  /status                   JSON status of everything
GET  /health                   200 OK / 503 with reasons (for container health checks)
GET  /api/session              who is signed in, their role, whether first-run setup is needed
POST /api/login                {"username", "password"} -> session cookie        POST /api/logout
POST /api/setup                {"code", "username", "password"}: first admin (code is in the log)
POST /api/password             {"current", "new"}: change your own password
GET  /api/users                (admin) list users
POST /api/users                (admin) {"action": "add|update|remove|revoke", "username", "role", "password"}
GET  /api/inspector?network=id the Icecast feed's metadata changes and what each one cued
POST /api/diagnose             (editor) {"network": id} or {"urls": [...], "username", "password"}: check
                               each stream step by step (address, route, connect, sign-in, audio, decode)
POST /api/triggers/test        {"rules": [...], "samples": [{"StreamTitle": "..."}, ...]} -> what each would cue
POST /api/cue                  {"action": "liner|legal_id|break_start|break_end|break_toggle",
                                "markets": ["kabc", ...] (optional, default all),
                                "network": "channelq" (optional: every market of one network),
                                "duration": 120, "break_id": "A", "category": "weather"}
POST /api/breaks               {"take": true|false, "markets": [...] or "network": id (default all)}:
                               take the network's local breaks, or skip them and stay on the network
GET  /api/config               the station YAML (text + parsed) and defaults, for the editor
POST /api/config/validate      {"config": {...}} or {"yaml": "..."} -> errors / warnings / restart needed
POST /api/config               same body (+ "restart": true) -> validate, back up, save, apply
POST /api/restart              restart the engine (all streams drop for a few seconds)
GET  /api/media?path=kabc/legal_ids   list folders + audio files under the media root
GET  /media/<path>?token=...   play an audio file (for preview in the browser)
POST /api/media/upload?path=<folder>&name=<file>   raw file body -> saved into the media root
POST /api/media/delete         {"path"}: move an audio file to <media root>/.trash (not deleted)

Sign-in: users (see auth.py for roles) get an HttpOnly session cookie. /health and /hls are open;
everything else needs a signed-in user, or "Authorization: Bearer <key>" with the optional automation
key (http.token / API_TOKEN), which acts with the role in http.token_role (default operator).
"""
from __future__ import annotations

import hmac
import json
import re
import logging
import os
import posixpath
import threading
import time
import urllib.parse
import zoneinfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .auth import ROLES, AuthError, UserStore, allowed
from .config import DEFAULTS, http_port_env
from .configstore import ConfigStore
from .library import AUDIO_EXTS
from .triggers import ACTIONS, Cue, TriggerParser, cue_summary

log = logging.getLogger(__name__)

UI_DIR = os.path.join(os.path.dirname(__file__), "ui")

MIME = {
    ".m3u8": "audio/mpegurl",
    ".ts": "video/mp2t",
    ".aac": "audio/aac",
    ".m4s": "video/iso.segment",
    ".mp4": "video/mp4",
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".mp2": "audio/mpeg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".aif": "audio/aiff",
    ".aiff": "audio/aiff",
}
MAX_UPLOAD = 512 * 1024 * 1024
_SAFE_NAME = re.compile(r"^[^/\\:*?\"<>|\x00-\x1f]{1,200}$")

_TIMEZONES = sorted(z for z in zoneinfo.available_timezones()
                    if z.startswith(("America/", "Pacific/", "US/", "Europe/", "Australia/", "Asia/", "Atlantic/"))
                    or z == "UTC")


COOKIE = "mc_session"
_CRED_RX = re.compile(r"(//)[^/@\s]+@")


def _redact(obj):
    """Hide user:password@ in URLs shown in status."""
    if isinstance(obj, str):
        return _CRED_RX.sub(r"\1***@", obj)
    if isinstance(obj, dict):
        return {k: _redact(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


def make_handler(engine, hls_root: str, token: str | None, store: ConfigStore | None,
                 users: UserStore | None = None, token_role: str = "operator"):
    class Handler(BaseHTTPRequestHandler):
        server_version = "marketcast"
        _who = None
        _cookie_out = None

        def log_message(self, fmt, *args):
            log.debug("http %s - %s", self.address_string(), fmt % args)

        # ------------------------------------------------------------ plumbing
        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            if self._cookie_out:
                self.send_header("Set-Cookie", self._cookie_out)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj, indent=1, default=str).encode(), "application/json",
                       {"Cache-Control": "no-store"})

        # ------------------------------------------------------------ who's asking
        def _cookie(self, value: str, max_age: int) -> str:
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else ""
            return f"{COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}{secure}"

        def _user(self) -> dict | None:
            """The signed-in user (cookie) or the automation key (Bearer)."""
            if self._who is not None:
                return self._who or None
            who = {}
            auth = self.headers.get("Authorization", "")
            if token and auth.startswith("Bearer ") and hmac.compare_digest(auth[7:], token):
                who = {"username": "api-key", "role": token_role, "_bearer": True}
            elif users:
                raw = ""
                for part in self.headers.get("Cookie", "").split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == COOKIE:
                        raw = v
                u = users.verify(raw)
                if u:
                    who = u
                    if u["_exp"] - time.time() < 6 * 3600:  # sliding session
                        self._cookie_out = self._cookie(users.issue(u), 12 * 3600)
            self._who = who
            return who or None

        def _need(self, role: str) -> bool:
            """True if allowed; otherwise sends 401/403 and returns False."""
            u = self._user()
            if not u:
                self._json(401, {"error": "sign in required"})
                return False
            if not allowed(u, role):
                self._json(403, {"error": f"needs the {role} role (you are {u['role']})"})
                return False
            return True

        def _by(self) -> str:
            u = self._user()
            return u["username"] if u else "?"

        # ------------------------------------------------------------ media
        def _media_root(self) -> str:
            return engine.cfg["media_root"]

        def _media_path(self, rel: str) -> tuple[str, str] | None:
            """(normalized relative path, absolute path) inside the media root, or None."""
            rel = posixpath.normpath("/" + (rel or "").replace("\\", "/")).lstrip("/")
            if rel in (".", ""):
                rel = ""
            if rel.startswith("..") or ":" in rel:
                return None
            root = os.path.realpath(self._media_root())
            full = os.path.realpath(os.path.join(root, *([p for p in rel.split("/") if p])))
            if full != root and not full.startswith(root + os.sep):
                return None  # symlink escape
            return rel, full

        def _media_list(self, query: dict):
            mp = self._media_path(query.get("path", [""])[0])
            if not mp:
                return self._json(400, {"error": "bad path"})
            rel, full = mp
            if not os.path.isdir(full):
                return self._json(404, {"error": f"no folder {rel or '/'}", "path": rel,
                                        "exists": False, "dirs": [], "files": []})
            dirs, files = [], []
            with os.scandir(full) as it:
                for e in sorted(it, key=lambda e: e.name.lower()):
                    if e.name.startswith("."):
                        continue
                    child = f"{rel}/{e.name}" if rel else e.name
                    if e.is_dir():
                        dirs.append({"name": e.name, "path": child})
                    elif os.path.splitext(e.name)[1].lower() in AUDIO_EXTS:
                        st = e.stat()
                        files.append({"name": e.name, "path": child, "size": st.st_size, "mtime": int(st.st_mtime)})
            return self._json(200, {"path": rel, "exists": True, "dirs": dirs, "files": files,
                                    "writable": os.access(full, os.W_OK)})

        def _media_file(self, rel: str):
            mp = self._media_path(urllib.parse.unquote(rel))
            if not mp or not os.path.isfile(mp[1]):
                return self._send(404, b"not found", "text/plain")
            full = mp[1]
            ext = os.path.splitext(full)[1].lower()
            if ext not in AUDIO_EXTS:
                return self._send(403, b"not an audio file", "text/plain")
            size = os.path.getsize(full)
            start, end = 0, size - 1
            rng = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
            if rng and (rng.group(1) or rng.group(2)):
                if rng.group(1):
                    start = int(rng.group(1))
                    end = min(int(rng.group(2)) if rng.group(2) else end, end)
                else:
                    start = max(0, size - int(rng.group(2)))
                if start > end:
                    return self._send(416, b"", "text/plain", {"Content-Range": f"bytes */{size}"})
            self.send_response(206 if rng else 200)
            self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-cache")
            if rng:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return None
            with open(full, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            return None

        def _media_upload(self, query: dict):
            mp = self._media_path(query.get("path", [""])[0])
            name = query.get("name", [""])[0].strip()
            if not mp or not _SAFE_NAME.match(name) or name.startswith("."):
                return self._json(400, {"error": "bad folder or file name"})
            if os.path.splitext(name)[1].lower() not in AUDIO_EXTS:
                return self._json(400, {"error": f"not an audio file type ({', '.join(sorted(AUDIO_EXTS))})"})
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_UPLOAD:
                return self._json(413, {"error": "file empty or too large"})
            rel, folder = mp
            dest = os.path.join(folder, name)
            if os.path.exists(dest) and query.get("overwrite", ["0"])[0] != "1":
                self.rfile.read(length)
                return self._json(409, {"error": f"{name} already exists"})
            tmp = os.path.join(folder, f".{name}.upload")
            try:
                os.makedirs(folder, exist_ok=True)
                with open(tmp, "wb") as f:
                    left = length
                    while left > 0:
                        chunk = self.rfile.read(min(65536, left))
                        if not chunk:
                            raise OSError("upload interrupted")
                        f.write(chunk)
                        left -= len(chunk)
                os.replace(tmp, dest)
            except OSError as e:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                code = 403 if isinstance(e, PermissionError) or getattr(e, "errno", 0) == 30 else 500
                return self._json(code, {"error": f"could not save ({e}); is the media folder mounted read-write?"})
            engine.cache.invalidate(dest)  # a replaced file must be decoded again
            log.info("media upload %s/%s (%d bytes) by %s", rel, name, length, self._by())
            return self._json(201, {"path": f"{rel}/{name}" if rel else name, "size": length})

        def _media_delete(self, body: dict):
            """Move a file into <media root>/.trash/ (hidden from listings) instead of deleting it."""
            mp = self._media_path(str(body.get("path") or ""))
            if not mp or not mp[0] or not os.path.isfile(mp[1]):
                return self._json(404, {"error": "no such file"})
            rel, full = mp
            if os.path.splitext(full)[1].lower() not in AUDIO_EXTS or rel.split("/")[0] == ".trash":
                return self._json(400, {"error": "only audio files can be removed"})
            trash = os.path.join(os.path.realpath(self._media_root()), ".trash")
            dest = os.path.join(trash, time.strftime("%Y%m%d-%H%M%S-") + rel.replace("/", "__"))
            try:
                os.makedirs(trash, exist_ok=True)
                os.replace(full, dest)
            except OSError as e:
                return self._json(403 if isinstance(e, PermissionError) else 500,
                                  {"error": f"could not remove ({e}); is the media folder mounted read-write?"})
            engine.cache.invalidate(full)
            log.info("media removed %s (moved to .trash) by %s", rel, self._by())
            return self._json(200, {"removed": rel, "trash": os.path.relpath(dest, os.path.realpath(self._media_root())).replace(os.sep, "/")})

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 4 * 1024 * 1024:
                raise ValueError("request too large")
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            return data

        def _static(self, root: str, rel: str, cache: str | None = None):
            rel = posixpath.normpath(urllib.parse.unquote(rel)).lstrip("/")
            if rel.startswith("..") or "\\" in rel:
                return self._send(400, b"bad path", "text/plain")
            full = os.path.join(root, *rel.split("/"))
            try:
                with open(full, "rb") as f:
                    body = f.read()
            except (FileNotFoundError, IsADirectoryError, PermissionError, NotADirectoryError):
                return self._send(404, b"not found", "text/plain")
            ext = os.path.splitext(full)[1].lower()
            if cache is None:
                cache = "no-cache, no-store" if ext == ".m3u8" else "max-age=60"
            self._send(200, body, MIME.get(ext, "application/octet-stream"), {"Cache-Control": cache})

        # ------------------------------------------------------------ GET
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/health":
                ok, problems = engine.healthy()
                return self._json(200 if ok else 503, {"ok": ok, "problems": problems})
            if path == "/status":
                if not self._need("viewer"):
                    return None
                st = _redact(engine.status())
                st["config_generation"] = engine.config_generation
                return self._json(200, st)
            if path.startswith("/hls/"):
                return self._static(hls_root, path[len("/hls/"):])
            if path in ("/", "/index.html"):
                return self._static(UI_DIR, "index.html", "no-cache")
            if path.startswith("/ui/"):
                return self._static(UI_DIR, path[len("/ui/"):], "no-cache")
            if path.startswith("/media/"):
                if not self._need("editor"):
                    return None
                return self._media_file(path[len("/media/"):])
            if path == "/api/media":
                if not self._need("editor"):
                    return None
                return self._media_list(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query))
            if path == "/api/session":
                u = self._user()
                return self._json(200, {
                    "user": {"username": u["username"], "role": u["role"]} if u else None,
                    "roles": list(ROLES),
                    "setup_required": bool(users and not users.has_users()),
                    "config_editable": bool(store and store.writable)})
            if path == "/api/inspector":
                if not self._need("viewer"):
                    return None
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                return self._inspector((q.get("network") or [None])[0])
            if path == "/api/users":
                if not self._need("admin"):
                    return None
                return self._json(200, {"users": users.list() if users else [], "roles": list(ROLES)})
            if path == "/api/config":
                if not self._need("editor"):
                    return None
                if not store:
                    return self._json(404, {"error": "no config file"})
                try:
                    text, user = store.read()
                except (OSError, ValueError) as e:
                    return self._json(500, {"error": str(e)})
                return self._json(200, {"path": store.path, "writable": store.writable, "yaml": text,
                                        "config": user, "defaults": DEFAULTS, "timezones": _TIMEZONES,
                                        "actions": sorted(ACTIONS), "generation": engine.config_generation,
                                        "running_markets": [m.id for m in engine.markets],
                                        "running_by_network": {e.network: [m.id for m in e.markets]
                                                               for e in getattr(engine, "engines", [])},
                                        "http_port_locked": http_port_env()})
            self._send(404, b"not found", "text/plain")

        # ------------------------------------------------------------ POST
        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            if not path.startswith("/api/"):
                return self._send(404, b"not found", "text/plain")
            # Cookie-authenticated writes must come from our own page (CSRF): browsers won't
            # let another site set this header without a CORS preflight, which we never grant.
            if "Bearer " not in self.headers.get("Authorization", "") and \
                    self.headers.get("X-Requested-With") != "marketcast":
                if not self._user() and path not in ("/api/login", "/api/setup"):
                    return self._json(401, {"error": "sign in required"})
                return self._json(403, {"error": "missing X-Requested-With: marketcast header"})
            if path == "/api/media/upload":
                if not self._need("editor"):
                    return None
                return self._media_upload(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query))
            try:
                body = self._body()
            except (ValueError, json.JSONDecodeError) as e:
                return self._json(400, {"error": str(e)})
            if path in ("/api/login", "/api/logout", "/api/setup", "/api/password", "/api/users"):
                return self._account(path, body)
            if path == "/api/media/delete":
                return self._media_delete(body) if self._need("editor") else None
            if path == "/api/cue":
                return self._cue(body) if self._need("operator") else None
            if path == "/api/breaks":
                return self._breaks(body) if self._need("operator") else None
            if path == "/api/diagnose":
                return self._diagnose(body) if self._need("editor") else None
            if path == "/api/triggers/test":
                return self._triggers_test(body) if self._need("viewer") else None
            if path == "/api/restart":
                if not self._need("editor"):
                    return None
                log.warning("restart requested by %s", self._by())
                self._json(202, {"restarting": True})
                threading.Timer(0.5, engine.request_restart).start()
                return None
            if path in ("/api/config", "/api/config/validate"):
                return self._config(body, save=path == "/api/config") if self._need("editor") else None
            return self._send(404, b"not found", "text/plain")

        def _account(self, path: str, body: dict):
            if not users:
                return self._json(404, {"error": "user accounts are not enabled"})
            client = self.client_address[0]
            try:
                if path == "/api/login":
                    u = users.authenticate(body.get("username", ""), body.get("password", ""), client)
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
                        return self._json(409, {"error": "already set up; sign in instead"})
                    if not users.setup_code or not hmac.compare_digest(str(body.get("code", "")).strip(),
                                                                       users.setup_code):
                        users._fails.setdefault(f"setup|{client}", []).append(time.time())
                        if users._throttled(f"setup|{client}") > 0:
                            return self._json(429, {"error": "too many wrong codes; wait 5 minutes"})
                        return self._json(403, {"error": "wrong setup code (it is in the server log)"})
                    u = users.add(body.get("username", ""), body.get("password", ""), "admin")
                    u = users.authenticate(u["username"], body.get("password", ""), client)  # records sign-in
                    self._cookie_out = self._cookie(users.issue(u), 12 * 3600)
                    log.warning("first admin account created: %s (from %s)", u["username"], client)
                    return self._json(201, {"user": {"username": u["username"], "role": u["role"]}})
                if path == "/api/password":
                    me = self._user()
                    if not me or me.get("_bearer"):
                        return self._json(401, {"error": "sign in required"})
                    users.authenticate(me["username"], body.get("current", ""), client)
                    u = users.update(me["username"], password=body.get("new", ""))
                    self._cookie_out = self._cookie(users.issue(u), 12 * 3600)  # other sessions end
                    log.info("password changed: %s", me["username"])
                    return self._json(200, {"ok": True})
                # /api/users (admin)
                if not self._need("admin"):
                    return None
                act, name = body.get("action"), body.get("username", "")
                if act == "add":
                    users.add(name, body.get("password", ""), body.get("role", "viewer"))
                elif act == "update":
                    users.update(name, role=body.get("role"), password=body.get("password") or None)
                elif act == "remove":
                    if name.lower() == self._by().lower():
                        return self._json(400, {"error": "you can't remove yourself"})
                    users.remove(name)
                elif act == "revoke":
                    users.revoke(name)
                else:
                    return self._json(400, {"error": "action must be add, update, remove or revoke"})
                log.info("users: %s %s by %s", act, name, self._by())
                return self._json(200, {"users": users.list()})
            except AuthError as e:
                return self._json(400 if path != "/api/login" else 401, {"error": str(e)})

        def _cue(self, body: dict):
            try:
                action = body.get("action")
                if action not in ACTIONS:
                    return self._json(400, {"error": f"action must be one of {sorted(ACTIONS)}"})
                cue = Cue(action=action, break_id=body.get("break_id"),
                          duration=float(body["duration"]) if body.get("duration") else None,
                          category=body.get("category"), raw=f"api:{action} by {self._by()}", source="api")
                markets = body.get("markets")
                if isinstance(markets, str):
                    markets = [markets]
                network = body.get("network") or None
                if network and not markets:
                    engine.inject(cue, None, network=network)
                else:
                    engine.inject(cue, markets)
            except KeyError as e:
                return self._json(404, {"error": str(e)})
            except (ValueError, TypeError) as e:
                return self._json(400, {"error": str(e)})
            target = markets or (f"network {network}" if network else "all markets")
            log.info("api cue %s -> %s by %s", action, target, self._by())
            return self._json(202, {"queued": action, "markets": markets or "all", "network": network})

        def _breaks(self, body: dict):
            take = body.get("take")
            if not isinstance(take, bool):
                return self._json(400, {"error": "send {\"take\": true} or {\"take\": false}"})
            markets = body.get("markets")
            if isinstance(markets, str):
                markets = [markets]
            network = body.get("network") or None
            cue = Cue(action="breaks_take" if take else "breaks_skip", raw=f"by {self._by()}", source="api")
            try:
                if network and not markets:
                    engine.inject(cue, None, network=network)
                else:
                    engine.inject(cue, markets)
            except KeyError as e:
                return self._json(404, {"error": str(e)})
            target = markets or (f"network {network}" if network else "all markets")
            log.info("breaks %s -> %s by %s", "take" if take else "skip", target, self._by())
            return self._json(202, {"take": take, "markets": markets or "all", "network": network})

        # ------------------------------------------------------------ Icecast inspector
        def _network_engine(self, network: str | None):
            engines = getattr(engine, "engines", None)
            if not engines:
                return engine
            return getattr(engine, "by_net", {}).get(network) or engines[0]

        def _inspector(self, network: str | None):
            e = self._network_engine(network)
            src = getattr(e, "source", None)
            cfg = getattr(e, "cfg", {}) or {}
            return self._json(200, _redact({
                "network": getattr(e, "network", "main"), "network_name": getattr(e, "network_name", "main"),
                "type": (cfg.get("source") or {}).get("type") or "icecast",
                "url": getattr(src, "current_url", None), "connected": getattr(src, "connected", False),
                "last_error": getattr(src, "last_error", None),
                "stream_info": getattr(src, "stream_info", {}),
                "metadata_blocks": getattr(src, "meta_blocks", 0),
                "rules": [{"match": r.get("match"), "action": r.get("action"), "field": r.get("field", "StreamTitle")}
                          for r in cfg.get("triggers") or []],
                "entries": list(getattr(src, "meta_log", []))[::-1],
            }))

        def _diagnose(self, body: dict):
            """Step-by-step check of incoming stream URLs: the network's, or ones being edited."""
            from .diagnose import diagnose_many
            e = self._network_engine(body.get("network"))
            src = (getattr(e, "cfg", {}) or {}).get("source") or {}
            urls = body.get("urls")
            if urls is None:
                urls = src.get("urls") or ([src["url"]] if src.get("url") else [])
                user, pw = src.get("username"), src.get("password")
            else:
                user = body.get("username") if body.get("username") is not None else src.get("username")
                pw = body.get("password") if body.get("password") is not None else src.get("password")
            if isinstance(urls, str):
                urls = [urls]
            urls = [str(u).strip() for u in urls if str(u).strip()][:6]
            if not urls:
                kind = src.get("type") or "icecast"
                return self._json(400, {"error": "no stream URLs to check" + (
                    f" (this network's source is {kind}: see its packet counters on Status)" if kind != "icecast" else "")})
            log.info("stream diagnosis of %d URL(s) by %s", len(urls), self._by())
            reports = diagnose_many([{"url": u, "username": user, "password": pw} for u in urls])
            return self._json(200, {"reports": reports})

        def _triggers_test(self, body: dict):
            """Run trigger rules (e.g. unsaved edits) over sample metadata, without cueing anything."""
            rules, samples = body.get("rules"), body.get("samples")
            if not isinstance(rules, list) or not isinstance(samples, list) or len(samples) > 1000:
                return self._json(400, {"error": "send {\"rules\": [...], \"samples\": [{...}, ...]} (at most 1000)"})
            try:
                parser = TriggerParser(rules)
            except Exception as e:  # noqa: BLE001 - bad regex, unknown action...
                return self._json(200, {"error": str(e), "results": []})
            out = []
            for s in samples:
                fields = s if isinstance(s, dict) else {"StreamTitle": str(s)}
                fields = {str(k): str(v) for k, v in fields.items()}
                out.append(cue_summary(parser.parse(fields)))
            return self._json(200, {"results": out})

        def _config(self, body: dict, save: bool):
            if not store:
                return self._json(404, {"error": "no config file"})
            try:
                _, current = store.read()
                text = body.get("yaml")
                user = store.parse(text) if text is not None else body.get("config")
                if not isinstance(user, dict):
                    return self._json(400, {"error": "send {\"config\": {...}} or {\"yaml\": \"...\"}"})
            except (OSError, ValueError) as e:
                return self._json(400, {"ok": False, "errors": [str(e)], "warnings": []})
            res = store.validate(user, current)
            cfg = res.pop("cfg")
            if not save or not res["ok"]:
                return self._json(200 if res["ok"] else 400, res)
            if not store.writable:
                return self._json(403, {**res, "ok": False, "errors": [f"{store.path} is read-only "
                                        "(mount the config folder read-write to edit from the UI)"]})
            try:
                res["backup"] = store.save(user=None if text is not None else user, text=text)
            except (OSError, ValueError) as e:
                return self._json(500, {**res, "ok": False, "errors": [f"save failed: {e}"]})
            log.info("config saved by %s (changed: %s)", self._by(), ", ".join(res["changed"]) or "nothing")
            if res["restart_needed"]:
                if body.get("restart"):
                    res["applied"] = "restarting"
                    self._json(200, res)
                    threading.Timer(0.5, engine.request_restart).start()
                    return None
                res["applied"] = "saved; restart needed"
                return self._json(200, res)
            try:
                engine.apply_config(cfg)
                res["applied"] = "live"
            except Exception as e:  # noqa: BLE001
                res["applied"] = "saved; live apply failed"
                res["warnings"].append(f"saved, but live apply failed ({e}); restart to apply")
            return self._json(200, res)

    return Handler


def start_http(engine, cfg: dict) -> ThreadingHTTPServer:
    h = cfg["http"]
    store = ConfigStore(cfg["_path"], cfg.get("_only")) if cfg.get("_path") else None
    users = UserStore(os.path.join(cfg["data_dir"], "users.json"))
    if users.setup_code:
        log.warning("No user accounts yet. Open the web UI and create the first admin with setup code %s "
                    "(or: python -m marketcast users add <name> --role admin)", users.setup_code)
    role = h.get("token_role") or "operator"
    if role not in ROLES:
        raise ValueError(f"http.token_role must be one of {ROLES}")
    srv = ThreadingHTTPServer((h["host"], int(h["port"])),
                              make_handler(engine, cfg["output_dir"], h.get("token"), store, users, role))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True, name="http").start()
    log.info("http listening on %s:%s  (web UI at http://%s:%s/)", h["host"], h["port"],
             "localhost" if h["host"] in ("0.0.0.0", "") else h["host"], h["port"])
    return srv
