"""Icecast output: the source-client connection, errors, reconnect, and output selection."""
import base64
import socket
import socketserver
import threading
import time

import pytest

from marketcast.engine import Engine
from marketcast.output import IcecastOutput, MarketOutputs


class Ingest:
    """Minimal Icecast: answers a source PUT like Icecast 2.4 and records what arrives."""

    def __init__(self, password="hackme", busy=()):
        self.good = "Basic " + base64.b64encode(f"source:{password}".encode()).decode()
        self.busy = set(busy)
        self.received: dict[str, bytearray] = {}
        self.headers: dict[str, dict] = {}
        self.conns: list[socket.socket] = []
        outer = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                head = self.rfile.readline().decode().split()
                hdr = {}
                for line in iter(self.rfile.readline, b"\r\n"):
                    k, _, v = line.decode().partition(":")
                    hdr[k.strip().lower()] = v.strip()
                mount = head[1]
                outer.headers[mount] = hdr
                if hdr.get("authorization") != outer.good:
                    self.wfile.write(b"HTTP/1.0 401 Unauthorized\r\n\r\n")
                    return
                if mount in outer.busy:
                    self.wfile.write(b"HTTP/1.0 403 Forbidden\r\n\r\n")
                    return
                self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                outer.conns.append(self.request)
                buf = outer.received.setdefault(mount, bytearray())
                while True:
                    try:
                        chunk = self.request.recv(65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk

        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def kick_all(self):
        for c in self.conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.conns.clear()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def wait(cond, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def out(port, **cfg):
    o = IcecastOutput("kabc", {"host": "127.0.0.1", "port": port, "password": "hackme", "mount": "/kabc",
                               "name": "KABC", "genre": "News", **cfg})
    o._conn_thread.start()  # just the connection side; no encoder needed
    return o


@pytest.fixture
def ingest():
    s = Ingest(busy={"/taken"})
    yield s
    s.close()


def test_connects_and_sends_headers(ingest):
    o = out(ingest.port)
    try:
        assert wait(lambda: o.connected)
        o.sock.sendall(b"ID3audio")
        assert wait(lambda: bytes(ingest.received.get("/kabc", b"")) == b"ID3audio")
        h = ingest.headers["/kabc"]
        assert h["content-type"] == "audio/mpeg" and h["ice-name"] == "KABC" and h["ice-genre"] == "News"
        assert o.status()["connected"] and o.status()["error"] is None
    finally:
        o.close()


def test_wrong_password_and_mount_in_use(ingest):
    bad = out(ingest.port, password="nope")
    taken = out(ingest.port, mount="/taken")
    try:
        assert wait(lambda: bad.last_error and taken.last_error)
        assert "wrong source password" in bad.last_error and not bad.connected
        assert "mount in use" in taken.last_error and not taken.alive
    finally:
        bad.close()
        taken.close()


def test_reconnects_after_server_drops_us(ingest):
    o = out(ingest.port)
    try:
        assert wait(lambda: o.connected)
        ingest.kick_all()
        # The next write notices; the pump would call _drop() exactly like this.
        assert wait(lambda: _send_fails(o))
        assert wait(lambda: o.connected and o.connects == 2, timeout=10)
    finally:
        o.close()


def _send_fails(o):
    try:
        if o.sock:
            o.sock.sendall(b"x" * 65536)
        return False
    except OSError as e:
        o._drop(f"connection lost: {e}")
        return True


def test_unreachable_server_reports_error():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens here
    o = out(port)
    try:
        assert wait(lambda: o.last_error is not None)
        assert not o.alive and o.status()["connects"] == 0
    finally:
        o.close()


def test_song_text():
    assert IcecastOutput.song_text({"current": {"artist": "Band", "title": "Song"}}) == "Band - Song"
    assert IcecastOutput.song_text({"current": {"artist": "KABC", "title": "KABC"}}) == "KABC"  # in a break
    assert IcecastOutput.song_text({"current": {"title": "", "artist": ""}}) is None


def test_output_spec_and_names():
    spec = Engine.output_spec({"id": "kabc", "name": "KABC Los Angeles", "outputs": ["icecast"],
                               "icecast": {"host": "h", "name": "{name}", "mount": "/kabc"}})
    assert spec == {"hls": False, "icecast": {"host": "h", "name": "KABC Los Angeles", "mount": "/kabc"}}
    assert Engine.output_spec({"id": "x"}) == {"hls": True, "icecast": None}


def test_live_reconfigure_keeps_hls(tmp_path, ingest):
    mo = MarketOutputs("kabc", str(tmp_path), {"mode": "ffmpeg"}, 2400, None, {"hls": True, "icecast": None})
    hls = mo.hls
    ice = {"host": "127.0.0.1", "port": ingest.port, "password": "hackme"}
    mo.reconfigure({"hls": True, "icecast": ice})
    assert mo.hls is hls and mo.ice is not None and mo.kinds == ["hls", "icecast"]  # HLS untouched
    mo.reconfigure({"hls": True, "icecast": ice})
    assert mo.kinds == ["hls", "icecast"]
    mo.reconfigure({"hls": False, "icecast": None})
    assert mo.kinds == []


def test_server_field_accepts_urls_and_host_port():
    import pytest as _pt
    from marketcast.output import normalize_icecast_server as n
    assert (lambda r: (r["host"], r["port"]))(n({"host": "ice.example.com:8010", "port": 8000})) == ("ice.example.com", 8010)
    r = n({"host": "https://ice.example.com/WSMW-HD2", "port": 8000})
    assert (r["host"], r["port"], r["tls"]) == ("ice.example.com", 443, True)
    assert n({"host": "http://10.1.2.3:8000/", "port": 8000})["host"] == "10.1.2.3"
    with _pt.raises(ValueError):
        n({"host": "bad host"})
