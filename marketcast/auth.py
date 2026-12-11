"""User accounts for the web UI and API.

Users live in <data_dir>/users.json (never in the station config, which people copy
around and commit). Passwords are hashed with scrypt. Sessions are signed cookies
(HMAC with a secret kept in the same file), so they survive an engine restart; each
user has a `ver` counter that is bumped on password change, role change or
"sign out everywhere", which invalidates their old cookies.

Roles, each including the ones below it:
  admin     manage users, plus everything an editor can do
  editor    change the config, upload audio, restart the engine
  operator  fire manual cues (liner / legal ID / break / rejoin)
  viewer    see status and the config, play audio previews
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

ROLES = ("viewer", "operator", "editor", "admin")
RANK = {r: i for i, r in enumerate(ROLES)}
SESSION_S = 12 * 3600              # sliding: renewed while the UI is open
MIN_PASSWORD = 8
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}


class AuthError(ValueError):
    pass


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hash_password(password: str, salt: bytes | None = None, **params) -> dict:
    salt = salt or secrets.token_bytes(16)
    p = {**_SCRYPT, **params}
    dk = hashlib.scrypt(password.encode(), salt=salt, n=p["n"], r=p["r"], p=p["p"], maxmem=64 * 1024 * 1024)
    return {"alg": "scrypt", **p, "salt": _b64(salt), "hash": _b64(dk)}


def check_password(password: str, rec: dict) -> bool:
    try:
        got = hash_password(password, _unb64(rec["salt"]), n=rec["n"], r=rec["r"], p=rec["p"])
    except (KeyError, ValueError):
        return False
    return hmac.compare_digest(got["hash"], rec["hash"])


class UserStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._fails: dict[str, list[float]] = {}
        self._mtime = None
        self._data = {"secret": _b64(secrets.token_bytes(32)), "users": {}}
        self._load()
        # One-time code needed to create the first admin from the web UI (printed in the log),
        # so whoever reaches a fresh install first can't just claim it.
        self.setup_code = None if self.has_users() else f"{secrets.randbelow(10 ** 6):06d}"

    # ------------------------------------------------------------ persistence
    def _load(self) -> None:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return
        if st.st_mtime == self._mtime:
            return
        with open(self.path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data.get("users"), dict) or not data.get("secret"):
            raise AuthError(f"{self.path} is not a marketcast users file")
        self._data, self._mtime = data, st.st_mtime

    def _save(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self._data, f, indent=1, sort_keys=True)
        os.replace(tmp, self.path)
        self._mtime = os.stat(self.path).st_mtime

    def reload(self) -> None:
        """Pick up changes made by the CLI while the server runs."""
        with self._lock:
            self._load()
            if self.has_users():
                self.setup_code = None

    # ------------------------------------------------------------ users
    def has_users(self) -> bool:
        return bool(self._data["users"])

    def get(self, name: str) -> dict | None:
        self.reload()
        return self._data["users"].get((name or "").lower())

    def list(self) -> list[dict]:
        self.reload()
        return [{"username": u["username"], "role": u["role"], "created": u.get("created"),
                 "last_login": u.get("last_login")}
                for _, u in sorted(self._data["users"].items())]

    def _admins(self) -> int:
        return sum(1 for u in self._data["users"].values() if u["role"] == "admin")

    def add(self, username: str, password: str, role: str) -> dict:
        username = (username or "").strip()
        if not _NAME.match(username):
            raise AuthError("username: letters, digits and . _ @ - only (max 64)")
        if role not in ROLES:
            raise AuthError(f"role must be one of {', '.join(ROLES)}")
        self._check_strength(password, username)
        with self._lock:
            self.reload()
            if username.lower() in self._data["users"]:
                raise AuthError(f"user {username} already exists")
            self._data["users"][username.lower()] = {
                "username": username, "role": role, "ver": 1, "created": int(time.time()),
                "last_login": None, "password": hash_password(password)}
            self._save()
            self.setup_code = None
        return self.get(username)

    def update(self, username: str, role: str | None = None, password: str | None = None) -> dict:
        with self._lock:
            self.reload()
            u = self._data["users"].get((username or "").lower())
            if not u:
                raise AuthError(f"no user {username}")
            if role is not None and role != u["role"]:
                if role not in ROLES:
                    raise AuthError(f"role must be one of {', '.join(ROLES)}")
                if u["role"] == "admin" and self._admins() == 1:
                    raise AuthError("can't demote the last admin")
                u["role"] = role
                u["ver"] += 1
            if password is not None:
                self._check_strength(password, u["username"])
                u["password"] = hash_password(password)
                u["ver"] += 1
            self._save()
            return u

    def revoke(self, username: str) -> None:
        """Sign the user out everywhere."""
        with self._lock:
            self.reload()
            u = self._data["users"].get((username or "").lower())
            if u:
                u["ver"] += 1
                self._save()

    def remove(self, username: str) -> None:
        with self._lock:
            self.reload()
            u = self._data["users"].get((username or "").lower())
            if not u:
                raise AuthError(f"no user {username}")
            if u["role"] == "admin" and self._admins() == 1:
                raise AuthError("can't remove the last admin")
            del self._data["users"][username.lower()]
            self._save()

    @staticmethod
    def _check_strength(password: str, username: str) -> None:
        if not isinstance(password, str) or len(password) < MIN_PASSWORD:
            raise AuthError(f"password must be at least {MIN_PASSWORD} characters")
        if password.lower() == username.lower():
            raise AuthError("password can't be the username")

    # ------------------------------------------------------------ login
    def _throttled(self, key: str) -> float:
        now = time.time()
        fails = [t for t in self._fails.get(key, []) if now - t < 300]
        self._fails[key] = fails
        if len(fails) >= 5:
            return 300 - (now - fails[-5])
        return 0.0

    def authenticate(self, username: str, password: str, client: str = "") -> dict:
        key = f"{(username or '').lower()}|{client}"
        with self._lock:
            wait = self._throttled(key)
            if wait > 0:
                raise AuthError(f"too many failed sign-ins; try again in {int(wait) + 1} s")
        u = self.get(username)
        # Hash even for unknown users so timing doesn't reveal which names exist.
        ok = check_password(password or "", u["password"] if u else _DUMMY)
        with self._lock:
            if not (u and ok):
                self._fails.setdefault(key, []).append(time.time())
                raise AuthError("wrong username or password")
            self._fails.pop(key, None)
            u["last_login"] = int(time.time())
            try:
                self._save()
            except OSError:
                pass
        return u

    # ------------------------------------------------------------ sessions
    def _sign(self, msg: str) -> str:
        return _b64(hmac.new(_unb64(self._data["secret"]), msg.encode(), hashlib.sha256).digest())

    def issue(self, u: dict, ttl: int = SESSION_S) -> str:
        msg = f"{_b64(u['username'].lower().encode())}.{u['ver']}.{int(time.time()) + ttl}"
        return f"{msg}.{self._sign(msg)}"

    def verify(self, cookie: str | None) -> dict | None:
        """Return the user for a valid, unexpired, unrevoked session cookie."""
        try:
            name_b, ver, exp, sig = (cookie or "").split(".")
            msg = f"{name_b}.{ver}.{exp}"
            if not hmac.compare_digest(sig, self._sign(msg)) or int(exp) < time.time():
                return None
            u = self.get(_unb64(name_b).decode())
            if not u or int(ver) != u["ver"]:
                return None
            return {**u, "_exp": int(exp)}
        except (ValueError, UnicodeDecodeError):
            return None


_DUMMY = hash_password("not-a-real-password", b"0123456789abcdef")


def allowed(user: dict | None, need: str) -> bool:
    return bool(user) and RANK.get(user["role"], -1) >= RANK[need]
