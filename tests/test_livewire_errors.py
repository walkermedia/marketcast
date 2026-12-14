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
