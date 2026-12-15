"""Pulling an Icecast stream that needs a username and password."""
import os
import socket
import subprocess
import sys
import time

import pytest

from marketcast.source import PcmBuffer, StreamError, make_source, redact_url, split_credentials
from marketcast.triggers import TriggerParser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASSWORD = "p@ss#w/rd:x?1%"   # every character that breaks a password typed into a URL


@pytest.mark.parametrize("url, expect", [
    ("http://host:8000/live", ("http://host:8000/live", None, None)),
    ("http://bob:secret@host:8000/live", ("http://host:8000/live", "bob", "secret")),
    ("https://bob:p%40ss@host/live?x=1", ("https://host/live?x=1", "bob", "p@ss")),
    (f"http://bob:{PASSWORD}@host:8000/live", ("http://host:8000/live", "bob", PASSWORD.replace("%", "%"))),
    ("http://bob:pw@[2001:db8::1]:8000/m", ("http://[2001:db8::1]:8000/m", "bob", "pw")),
    ("http://host/mount@weird", ("http://host/mount@weird", None, None)),
    ("http://bob@host/live", ("http://host/live", "bob", "")),
])
def test_split_credentials(url, expect):
    clean, user, pw = split_credentials(url)
    assert (clean, user) == expect[:2]
    if expect[2] is not None and "%" not in expect[2]:
        assert pw == expect[2]


def test_split_credentials_with_unencoded_special_password():
    clean, user, pw = split_credentials(f"http://bob:{PASSWORD}@host:8000/live")
    assert clean == "http://host:8000/live" and user == "bob"
    assert pw.startswith("p@ss#w/rd:x?1")   # the trailing % isn't a valid escape, so it stays


def test_redact_never_shows_the_password():
    for url in (f"http://bob:{PASSWORD}@host:8000/live", "https://bob:secret@host/live"):
        r = redact_url(url)
        assert "bob:***@host" in r and "secret" not in r and "w/rd" not in r
    assert redact_url("http://host/live") == "http://host/live"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="module")
def locked_server(tmp_path_factory):
    mp3 = tmp_path_factory.mktemp("ice") / "loop.mp3"
    mp3.write_bytes(bytes(64 * 1024))
    port = free_port()
    p = subprocess.Popen([sys.executable, os.path.join(ROOT, "tools", "fake_icecast.py"), "--file", str(mp3),
                          "--port", str(port), "--user", "listener", "--password", PASSWORD],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield port
    p.kill()


def source(**cfg):
    return make_source({"type": "icecast", "urls": ["http://unused/"], "timeout_s": 3, **cfg},
                       TriggerParser([]), PcmBuffer(1, 2), 0)


def connect(src, url):
    sock, f, headers = src._connect(url)
    sock.close()
    return headers


def test_no_password_explains_401(locked_server):
    with pytest.raises(StreamError, match="wants a username and password"):
        connect(source(), f"http://127.0.0.1:{locked_server}/channelq")


def test_wrong_password_explains_401(locked_server):
    with pytest.raises(StreamError, match="refused the username/password") as e:
        connect(source(username="listener", password="nope"), f"http://127.0.0.1:{locked_server}/channelq")
    assert "nope" not in str(e.value)


def test_username_and_password_fields(locked_server):
    h = connect(source(username="listener", password=PASSWORD), f"http://127.0.0.1:{locked_server}/channelq")
    assert h["icy-metaint"] == "8192"


def test_password_typed_into_the_url(locked_server):
    h = connect(source(), f"http://listener:{PASSWORD}@127.0.0.1:{locked_server}/channelq")
    assert h["icy-name"] == "fake ChannelQ"


def test_unknown_host_and_closed_port_are_explained():
    with pytest.raises(StreamError, match="can't look up"):
        connect(source(), "http://no-such-host.invalid/live")
    with pytest.raises(StreamError, match="refused the connection|no answer"):
        connect(source(), f"http://127.0.0.1:{free_port()}/live")


# ------------------------------------------------------------------ stream diagnosis
from marketcast.diagnose import diagnose_stream  # noqa: E402


def steps(rep):
    return {s["step"]: s["status"] for s in rep["steps"]}


def test_diagnose_good_stream_with_sign_in(locked_server):
    rep = diagnose_stream(f"http://127.0.0.1:{locked_server}/channelq", "listener", PASSWORD, listen_s=1.5)
    st = steps(rep)
    assert st["Connect"] == "ok" and st["Request"] == "ok" and st["Audio"] == "ok"
    assert "Decode" in st          # the fake loops zero bytes, so decoding fails or ffmpeg is missing: either way reported
    assert PASSWORD not in str(rep)


def test_diagnose_explains_sign_in_problems(locked_server):
    rep = diagnose_stream(f"http://127.0.0.1:{locked_server}/channelq", listen_s=1)
    assert rep["result"] == "fail" and "wants a username and password" in rep["summary"]
    rep = diagnose_stream(f"http://127.0.0.1:{locked_server}/channelq", "listener", "nope", listen_s=1)
    assert "refused the username/password" in rep["summary"] and "nope" not in str(rep)


def test_diagnose_url_and_port_problems():
    rep = diagnose_stream("172.16.68.72:3030/stream")
    assert rep["result"] == "fail" and "http://172.16.68.72:3030/stream" in rep["steps"][0]["hint"]
    rep = diagnose_stream(f"http://127.0.0.1:{free_port()}/x")
    assert "refused port" in rep["summary"]
    rep = diagnose_stream("http://no-such-host.invalid/live")
    assert "can't be looked up" in rep["summary"]


@pytest.fixture
def odd_server():
    """A web server that answers like a misconfigured stream URL would."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            pages = {"/": ("text/html", b"<html>Icecast Status</html>"),
                     "/listen.pls": ("audio/x-scpls", b"[playlist]\nFile1=http://stream.example.com:8000/live\n"),
                     "/live.m3u8": ("application/vnd.apple.mpegurl", b"#EXTM3U\n")}
            if self.path not in pages:
                self.send_response(404)
                self.end_headers()
                return
            ctype, body = pages[self.path]
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_diagnose_spots_pages_playlists_hls_and_404(odd_server):
    assert "web page" in diagnose_stream(odd_server + "/")["summary"]
    rep = diagnose_stream(odd_server + "/listen.pls")
    assert "playlist" in rep["summary"] and "stream.example.com:8000/live" in rep["summary"]
    assert "HLS" in diagnose_stream(odd_server + "/live.m3u8")["summary"]
    assert "404" in diagnose_stream(odd_server + "/nope")["summary"]
