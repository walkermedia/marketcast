"""HTTP API: media browsing, preview, upload, and auth."""
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from marketcast.api import make_handler
from marketcast.auth import UserStore


class FakeCache:
    def __init__(self):
        self.invalidated = []

    def invalidate(self, path):
        self.invalidated.append(path)


class FakeEngine:
    def __init__(self, media):
        self.cfg = {"media_root": str(media)}
        self.cache = FakeCache()
        self.markets = []
        self.config_generation = 0
        self.cues = []

    def status(self):
        return {"source": {"url": "http://user:secret@origin:8000/channelq"}, "markets": 0}

    def inject(self, cue, markets):
        self.cues.append((cue, markets))


@pytest.fixture
def server(tmp_path):
    media = tmp_path / "media"
    (media / "kabc" / "legal_ids").mkdir(parents=True)
    (media / "kabc" / "legal_ids" / "id1.wav").write_bytes(b"RIFF" + bytes(996))
    (media / "kabc" / "legal_ids" / "notes.txt").write_text("not audio")
    (tmp_path / "secret.wav").write_bytes(b"secret")
    eng = FakeEngine(media)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, str(tmp_path / "hls"), "tok", None,
                                                             UserStore(str(tmp_path / "users.json")), "editor"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", media, eng
    srv.shutdown()
    srv.server_close()


def req(url, data=None, headers=None, token="tok", method=None):
    h = dict(headers or {})
    if token:
        h["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def test_list_only_audio_and_needs_auth(server):
    base, _, _ = server
    code, body, _ = req(f"{base}/api/media?path=kabc/legal_ids")
    assert code == 200
    d = json.loads(body)
    assert [f["path"] for f in d["files"]] == ["kabc/legal_ids/id1.wav"]
    assert req(f"{base}/api/media?path=kabc", token=None)[0] == 401


def test_traversal_is_clamped(server):
    base, _, _ = server
    code, body, _ = req(f"{base}/api/media?path=../..")
    assert code == 200 and json.loads(body)["path"] == ""          # clamped to the media root
    assert req(f"{base}/media/..%2fsecret.wav")[0] == 404
    assert req(f"{base}/media/kabc/legal_ids/notes.txt")[0] == 403


def test_preview_and_range(server):
    base, _, _ = server
    code, body, hdr = req(f"{base}/media/kabc/legal_ids/id1.wav")
    assert code == 200 and len(body) == 1000 and hdr["Content-Type"] == "audio/wav"
    code, body, hdr = req(f"{base}/media/kabc/legal_ids/id1.wav", headers={"Range": "bytes=10-19"})
    assert code == 206 and len(body) == 10 and hdr["Content-Range"] == "bytes 10-19/1000"
    assert req(f"{base}/media/kabc/legal_ids/id1.wav?token=bad", token=None)[0] == 401


def test_upload_rules(server):
    base, media, eng = server
    url = f"{base}/api/media/upload?path=kxyz/legal_ids&name=KXYZ%20ID.wav"
    code, body, _ = req(url, data=b"RIFFdata", method="POST")
    assert code == 201 and json.loads(body)["path"] == "kxyz/legal_ids/KXYZ ID.wav"
    assert (media / "kxyz" / "legal_ids" / "KXYZ ID.wav").read_bytes() == b"RIFFdata"
    assert req(url, data=b"x", method="POST")[0] == 409                       # no silent overwrite
    assert req(url + "&overwrite=1", data=b"new", method="POST")[0] == 201
    assert eng.cache.invalidated[-1].endswith("KXYZ ID.wav")
    assert req(f"{base}/api/media/upload?path=kxyz&name=run.sh", data=b"x", method="POST")[0] == 400
    assert req(f"{base}/api/media/upload?path=kxyz&name=..%2Fx.wav", data=b"x", method="POST")[0] == 400
    assert req(f"{base}/api/media/upload?path=../../&name=x.wav", data=b"x", method="POST")[0] == 201
    assert (media / "x.wav").exists()                                         # landed inside the root
    assert req(url, data=b"x", method="POST", token=None)[0] == 401


def test_remove_moves_to_trash(server):
    base, media, eng = server
    call = lambda body: req(f"{base}/api/media/delete", data=json.dumps(body).encode(), method="POST",
                            headers={"Content-Type": "application/json"})
    code, body, _ = call({"path": "kabc/legal_ids/id1.wav"})
    assert code == 200
    assert not (media / "kabc" / "legal_ids" / "id1.wav").exists()
    trashed = list((media / ".trash").iterdir())
    assert len(trashed) == 1 and trashed[0].name.endswith("kabc__legal_ids__id1.wav")
    assert eng.cache.invalidated[-1].endswith("id1.wav")
    code, body, _ = req(f"{base}/api/media?path=")
    assert ".trash" not in [d["name"] for d in json.loads(body)["dirs"]]       # hidden from browsing
    assert call({"path": "kabc/legal_ids/notes.txt"})[0] == 400                 # audio files only
    assert call({"path": "../secret.wav"})[0] == 404                            # can't leave the root
    assert call({"path": json.loads(body)["path"]})[0] == 404                   # not a folder
    assert call({"path": ".trash/" + trashed[0].name})[0] == 400                # not out of the trash
    assert req(f"{base}/api/media/delete", data=b"{}", method="POST", token=None)[0] == 401


# ---------------------------------------------------------------- accounts
class Browser:
    """Keeps the session cookie and sends the header our page sends."""

    def __init__(self, base):
        self.base, self.cookie = base, ""

    def call(self, path, body=None, csrf=True):
        h = {"Cookie": self.cookie}
        if csrf:
            h["X-Requested-With"] = "marketcast"
        data = json.dumps(body).encode() if body is not None else None
        code, raw, hdr = req(self.base + path, data=data, headers=h, token=None,
                             method="POST" if body is not None else "GET")
        sc = hdr.get("Set-Cookie") if hdr else None
        if sc:
            self.cookie = sc.split(";")[0]
        try:
            return code, json.loads(raw)
        except ValueError:
            return code, raw


@pytest.fixture
def site(tmp_path):
    media = tmp_path / "media"
    media.mkdir()
    users = UserStore(str(tmp_path / "users.json"))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(FakeEngine(media), str(tmp_path), None, None, users))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", users
    srv.shutdown()
    srv.server_close()


def test_first_run_setup_needs_code(site):
    base, users = site
    b = Browser(base)
    assert b.call("/api/session")[1]["setup_required"] is True
    assert b.call("/api/setup", {"code": "000000x", "username": "boss", "password": "longenough"})[0] == 403
    code, d = b.call("/api/setup", {"code": users.setup_code, "username": "boss", "password": "longenough"})
    assert code == 201 and d["user"]["role"] == "admin"
    assert b.call("/api/session")[1]["user"] == {"username": "boss", "role": "admin"}  # signed in already
    assert Browser(base).call("/api/setup", {"code": "x", "username": "evil", "password": "longenough"})[0] == 409


def test_roles_and_csrf(site):
    base, users = site
    users.add("boss", "adminpass1", "admin")
    users.add("ops", "operator1", "operator")
    anon = Browser(base)
    assert anon.call("/status")[0] == 401
    assert anon.call("/api/login", {"username": "ops", "password": "wrong-one"})[0] == 401
    ops = Browser(base)
    assert ops.call("/api/login", {"username": "OPS", "password": "operator1"})[0] == 200   # names case-insensitive
    assert "HttpOnly" in req(base + "/api/login", json.dumps({"username": "ops", "password": "operator1"}).encode(),
                             {"X-Requested-With": "marketcast"}, token=None)[2]["Set-Cookie"]
    assert ops.call("/api/config")[0] == 403                       # editor only
    assert ops.call("/api/users")[0] == 403
    assert ops.call("/api/media?path=")[0] == 403
    assert ops.call("/api/restart", {})[0] == 403
    assert ops.call("/api/cue", {"action": "nonsense"})[0] == 400  # allowed through to validation
    assert ops.call("/api/cue", {"action": "liner"}, csrf=False)[0] == 403   # cross-site form post
    boss = Browser(base)
    boss.call("/api/login", {"username": "boss", "password": "adminpass1"})
    code, d = boss.call("/api/users", {"action": "add", "username": "eng", "password": "engineer1", "role": "editor"})
    assert code == 200 and {u["username"] for u in d["users"]} == {"boss", "ops", "eng"}
    assert boss.call("/api/users", {"action": "remove", "username": "boss"})[0] == 400  # not yourself
    assert boss.call("/api/users", {"action": "add", "username": "x", "password": "short", "role": "viewer"})[0] == 400
    # demoting/revoking ends that user's existing sessions
    boss.call("/api/users", {"action": "update", "username": "ops", "role": "viewer"})
    assert ops.call("/status")[0] == 401
    assert ops.call("/api/login", {"username": "ops", "password": "operator1"})[0] == 200
    code, st = ops.call("/status")
    assert code == 200 and "secret" not in json.dumps(st)            # credentials in URLs are hidden
    assert ops.call("/api/cue", {"action": "liner"})[0] == 403


def test_password_change_and_logout(site):
    base, users = site
    users.add("eng", "engineer1", "editor")
    a, b = Browser(base), Browser(base)
    a.call("/api/login", {"username": "eng", "password": "engineer1"})
    b.call("/api/login", {"username": "eng", "password": "engineer1"})
    assert a.call("/api/password", {"current": "nope-nope", "new": "engineer2"})[0] == 400
    assert a.call("/api/password", {"current": "engineer1", "new": "engineer2"})[0] == 200
    assert a.call("/status")[0] == 200            # this browser got a fresh cookie
    assert b.call("/status")[0] == 401            # the other one was signed out
    a.call("/api/logout", {})
    assert a.call("/status")[0] == 401


def test_login_lockout(site):
    base, users = site
    users.add("ops", "operator1", "operator")
    b = Browser(base)
    for _ in range(5):
        assert b.call("/api/login", {"username": "ops", "password": "bad-guess"})[0] == 401
    code, d = b.call("/api/login", {"username": "ops", "password": "operator1"})
    assert code == 401 and "too many" in d["error"]


def test_store_survives_reload(tmp_path):
    p = str(tmp_path / "users.json")
    s1 = UserStore(p)
    u = s1.add("eng", "engineer1", "editor")
    cookie = s1.issue(u)
    s2 = UserStore(p)                              # e.g. after an engine restart
    assert s2.verify(cookie)["username"] == "eng"
    assert s2.setup_code is None
    assert s2.verify(cookie[:-2] + "xx") is None   # tampered
    assert "engineer1" not in open(p).read()
