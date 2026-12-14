import socket
import time

from marketcast.source import PcmBuffer, RtpSource
from marketcast.triggers import TriggerParser


def _src(cfg):
    return RtpSource({"type": "livewire", "timeout_s": 0.5, "reconnect_s": 30, **cfg},
                     TriggerParser([]), PcmBuffer(0.5, 4), 0)


def _wait_error(s, t=3):
    s.start()
    end = time.time() + t
    while time.time() < end and not s.last_error:
        time.sleep(0.05)
    s.stop.set()
    return s.last_error or ""


def test_join_on_an_address_this_host_does_not_have():
    err = _wait_error(_src({"channel": 1885, "interface": "10.99.99.99"}))
    assert "can't join Livewire group 239.192.7.93" in err
    assert "10.99.99.99 must be an IP address of this server" in err
    assert "MARKETCAST_NETWORK_MODE=host" in err


def test_no_audio_ever_arrives():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    err = _wait_error(_src({"address": f"127.0.0.1:{port}"}))
    assert "no audio arrived" in err and "IGMP" in err and "MARKETCAST_NETWORK_MODE=host" in err


def _rtp(seq, ts, ssrc, frames=240):
    hdr = bytes([0x80, 97]) + seq.to_bytes(2, "big") + ts.to_bytes(4, "big") + ssrc.to_bytes(4, "big")
    return hdr + b"\x00\x10\x00" * 2 * frames  # L24 stereo


def test_second_stream_on_the_same_port_is_ignored_not_mixed():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    src = _src({"address": f"127.0.0.1:{port}", "timeout_s": 2})
    src.start()
    time.sleep(0.3)
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for i in range(50):   # stream A and an unrelated stream B, interleaved
        tx.sendto(_rtp(1000 + i, 48000 + 240 * i, 0xAAAA), ("127.0.0.1", port))
        tx.sendto(_rtp(7 + 3 * i, 5 + 999 * i, 0xBBBB), ("127.0.0.1", port))
        time.sleep(0.002)
    time.sleep(0.3)
    src.stop.set()
    tx.close()
    st = src.status()
    assert st["packets"] == 50 and st["other_stream_packets"] == 50
    assert st["late_packets"] == 0 and st["lost_packets"] == 0
    assert st["sender"].endswith("0000aaaa")
