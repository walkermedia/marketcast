"""Livewire/GPIO input pieces: drift correction and relay edge detection."""
import numpy as np

from marketcast.audio import SR
from marketcast.gpio import LwrpGpio
from marketcast.source import PcmBuffer, livewire_address


def test_drift_correction_holds_latency():
    b = PcmBuffer(prebuffer_s=0.5, max_s=4.0)
    n = 2400
    push = int(n * 1.001)  # sender clock 1000 ppm fast
    for _ in range(int(0.6 * SR / n)):
        b.push(np.zeros((push, 2), np.float32))
    for _ in range(4000):  # 200 s
        b.push(np.zeros((push, 2), np.float32))
        data, _, used = b.read(n)
        assert data is not None and data.shape == (n, 2)
    st = b.status()
    assert st["overflows"] == 0 and st["underruns"] == 0 and st["drift_corrections"] > 0
    assert abs(st["buffered_s"] - 0.5) < 0.2


def test_livewire_channel_address():
    assert livewire_address(1234) == "239.192.4.210"
    assert livewire_address(1) == "239.192.0.1"


def test_gpio_edges_fire_after_baseline():
    fired = []
    g = LwrpGpio({"host": "x", "debounce_ms": 0, "map": [
        {"port": 1, "pin": 1, "on": "closed", "action": "break_start", "duration": 90},
        {"port": 1, "pin": 1, "on": "open", "action": "break_end"},
        {"port": 1, "pin": 2, "on": "closed", "action": "legal_id"}]}, fired.append)
    g.handle_line("GPI 1 lhhhh")          # baseline: relay already closed -> no cue
    assert fired == []
    g.handle_line("GPI 1 hlhhh")          # pin1 opens, pin2 closes
    g.handle_line("GPI 1 Lhhhh")          # pin1 closes (uppercase accepted), pin2 opens
    assert [c.action for c in fired] == ["break_end", "legal_id", "break_start"]
    assert fired[2].duration == 90


def test_gpio_map_from_yaml():
    import yaml
    cfg = yaml.safe_load("""
map:
  - { port: 1, pin: 1, when: closed, action: break_start }
  - { port: 1, pin: 1, on: open, action: break_end }   # legacy key that YAML turns into True
""")
    fired = []
    g = LwrpGpio({"host": "x", "debounce_ms": 0, **cfg}, fired.append)
    g.handle_line("GPI 1 hhhhh")
    g.handle_line("GPI 1 lhhhh")
    g.handle_line("GPI 1 hhhhh")
    assert [c.action for c in fired] == ["break_start", "break_end"]


def test_pulse_with_contact_bounce_is_one_cue():
    fired = []
    g = LwrpGpio({"host": "x", "map": [{"port": 1, "pin": 1, "when": "closed", "action": "break_start"}]},
                 fired.append)  # default 250 ms debounce
    for line in ("GPI 1 hhhhh", "GPI 1 lhhhh", "GPI 1 hhhhh", "GPI 1 lhhhh", "GPI 1 hhhhh"):
        g.handle_line(line)   # close-bounce-close-open within a few ms
    assert len(fired) == 1
