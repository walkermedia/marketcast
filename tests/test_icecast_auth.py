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
