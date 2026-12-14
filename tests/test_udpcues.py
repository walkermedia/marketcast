import socket
import time

import pytest

from marketcast.engine import Engine
from marketcast.udpcues import UdpCues, compile_rules


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _listener(cfg):
    got = []
    u = UdpCues({"bind": "127.0.0.1", "port": _free_port(), **cfg}, got.append)
    u.start()
    for _ in range(100):
        if u.listening:
            break
        time.sleep(0.02)
    assert u.listening, u.last_error
    return u, got


def _send(u, payload: bytes, wait_for=1):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.sendto(payload, ("127.0.0.1", u.port))
    t = time.time()
    while u.received < wait_for and time.time() - t < 2:
        time.sleep(0.01)


RULES = [{"match": "^BREAK", "action": "break_start", "duration": 120},
         {"match": "^REJOIN", "action": "break_end"},
         {"match": "LEGAL ?ID", "action": "legal_id"},
         {"hex": "FF 01 02", "action": "liner", "category": "weather"}]


def test_text_messages_over_a_real_socket():
    u, got = _listener({"map": RULES})
    try:
        _send(u, b"BREAK id=B\r\n", 1)
        _send(u, b"legal id", 2)
        _send(u, b"something else", 3)
        time.sleep(0.05)
        assert [c.action for c in got] == ["break_start", "legal_id"]
        assert got[0].duration == 120 and got[0].break_id == "B" and got[0].source == "udp"
        assert u.recent[0]["actions"] == [] and u.recent[0]["message"] == "something else"
        assert u.status()["received"] == 3 and u.status()["events"] == 2
    finally:
        u.stop.set()


def test_hex_rule_and_binary_display():
    u, got = _listener({"map": RULES})
    try:
        _send(u, bytes([0x00, 0xFF, 0x01, 0x02, 0x7F]))
        time.sleep(0.05)
        assert [c.action for c in got] == ["liner"] and got[0].category == "weather"
        assert u.recent[0]["message"].startswith("hex 00 FF 01 02")
    finally:
        u.stop.set()


def test_duration_from_message_and_debounce():
    u, got = _listener({"map": [{"match": "^SPOT", "action": "break_start"}], "debounce_ms": 500})
    try:
        _send(u, b"SPOT dur=90", 1)
        _send(u, b"SPOT dur=90", 2)   # repeat inside the debounce window: one cue
        time.sleep(0.05)
        assert len(got) == 1 and got[0].duration == 90
    finally:
        u.stop.set()


def test_allow_list_and_live_rule_swap():
    u, got = _listener({"map": RULES, "allow": ["10.9.9.9"]})
    try:
        _send(u, b"BREAK", 1)
        time.sleep(0.05)
        assert got == [] and u.recent[0]["ignored"]
        u.set_rules({"map": [{"match": "^BREAK", "action": "break_toggle"}], "allow": ["127.0.0.0/8"]})
        _send(u, b"BREAK", 2)
        time.sleep(0.05)
        assert [c.action for c in got] == ["break_toggle"]
    finally:
        u.stop.set()


def test_port_in_use_is_reported_not_fatal():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
        busy.bind(("127.0.0.1", 0))
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            pass
        u = UdpCues({"bind": "127.0.0.1", "port": busy.getsockname()[1], "map": RULES}, lambda c: None)
        u.start()
        time.sleep(0.3)
        u.stop.set()
        # Either the OS let us share it (SO_REUSEADDR) or the error is reported; never a crash.
        assert u.listening or u.last_error


@pytest.mark.parametrize("rule, msg", [
    ({"action": "nope", "match": "x"}, "unknown action"),
    ({"action": "liner"}, "needs match"),
    ({"action": "liner", "hex": "F"}, "pairs of hex"),
    ({"action": "liner", "match": "("}, "bad pattern"),
    ({"action": "break_start", "match": "x", "duration": -1}, "more than 0"),
])
def test_bad_rules(rule, msg):
    with pytest.raises(ValueError, match=msg):
        compile_rules([rule])


def test_rejoin_guess_includes_udp():
    base = {"engine": {}, "source": {"type": "livewire"}, "triggers": []}
    assert Engine._feed_sends_rejoin({**base, "udp": {"port": 5005, "map": [{"match": "x", "action": "break_end"}]}})
    assert not Engine._feed_sends_rejoin({**base, "udp": {"port": 5005, "map": [{"match": "x", "action": "break_start"}]}})
