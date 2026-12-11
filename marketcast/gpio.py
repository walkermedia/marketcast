"""Satellite-receiver relay cues via Livewire GPIO (LWRP).

Wire the receiver's relay outputs into an Axia GPIO node (or any device that
speaks LWRP), then map port/pin transitions to actions:

  gpio:
    host: 10.0.0.50          # GPIO node (or xNode / Pathfinder) running LWRP on TCP 93
    password: ""             # only if the node requires LOGIN
    map:                     # pulsed relays: act on the closure only
      - { port: 1, pin: 1, when: closed, action: break_start }
      - { port: 1, pin: 2, when: closed, action: break_end }
      - { port: 1, pin: 3, when: closed, action: legal_id }
      - { port: 1, pin: 4, when: closed, action: liner }

  Other pulse schemes: a fixed-length break per relay
  ({..., action: break_start, duration: 60}), or one relay that pulses at both
  ends of the break (action: break_toggle). Held relays: use `when: open` for the end.

LWRP reports pin state as letters, e.g. "GPI 1 hlhhh": l = low = relay closed,
h = high = open. The first report after connecting is taken as the baseline and
never fires a cue (so a reconnect can't start a break by itself).

Cues are stamped onto the newest network audio received at that moment, so they
line up with the audio regardless of the jitter-buffer delay.
"""
from __future__ import annotations

import logging
import socket
import threading
import time

from .triggers import ACTIONS, Cue

log = logging.getLogger(__name__)


class LwrpGpio:
    def __init__(self, cfg: dict, emit, debounce_ms: float = 250):
        self.host = cfg["host"]
        self.port = int(cfg.get("port", 93))
        self.password = cfg.get("password") or ""
        self.emit = emit
        self.debounce = float(cfg.get("debounce_ms", debounce_ms)) / 1000.0
        self.rules = []
        for r in cfg.get("map", []):
            if r["action"] not in ACTIONS:
                raise ValueError(f"gpio map: unknown action {r['action']!r}")
            # `when:` is the documented key. YAML 1.1 turns a bare `on:` key into True, so accept that too.
            on = str(r.get("when", r.get("on", r.get(True, "closed")))).lower()
            if on not in ("closed", "open", "low", "high"):
                raise ValueError(f"gpio map: 'when' must be closed or open, got {on!r}")
            self.rules.append({"port": int(r["port"]), "pin": int(r["pin"]),
                               "closed": on in ("closed", "low"), "action": r["action"],
                               "duration": r.get("duration"), "break_id": r.get("break_id"),
                               "category": r.get("category")})
        self.states: dict[int, str] = {}
        self._last_fire: dict[tuple, float] = {}
        self.connected = False
        self.last_error = None
        self.events = 0
        self.stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="gpio")

    def start(self) -> None:
        self._thread.start()

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                self._run_once()
            except Exception as e:  # noqa: BLE001 - always reconnect
                self.last_error = f"{type(e).__name__}: {e}"
                log.warning("gpio %s:%d: %s", self.host, self.port, self.last_error)
            self.connected = False
            self.states.clear()  # re-baseline after reconnect
            self.stop.wait(2)

    def _run_once(self) -> None:
        with socket.create_connection((self.host, self.port), timeout=10) as s:
            s.settimeout(30)
            if self.password:
                s.sendall(f"LOGIN {self.password}\n".encode())
            s.sendall(b"ADD GPI\nGPI\n")  # subscribe to changes, then ask for current state
            self.connected = True
            log.info("gpio connected to %s:%d", self.host, self.port)
            s.settimeout(5)
            pending = b""
            last_ping = time.monotonic()
            while not self.stop.is_set():
                try:
                    data = s.recv(4096)
                    if not data:
                        raise ConnectionError("closed by GPIO node")
                    pending += data
                    *lines, pending = pending.split(b"\n")
                    for line in lines:
                        self.handle_line(line.decode("ascii", "replace").strip())
                except socket.timeout:
                    pass
                if time.monotonic() - last_ping > 20:  # keep idle connections alive
                    s.sendall(b"VER\n")
                    last_ping = time.monotonic()

    def handle_line(self, line: str) -> None:
        parts = line.split()
        if len(parts) < 3 or parts[0].upper() != "GPI" or not parts[1].isdigit():
            return
        port, state = int(parts[1]), parts[2].lower()
        prev = self.states.get(port)
        self.states[port] = state
        if prev is None:
            log.info("gpio port %d baseline %s", port, state)
            return
        for pin in range(min(len(state), len(prev))):
            if state[pin] == prev[pin]:
                continue
            closed = state[pin] == "l"
            for r in self.rules:
                if r["port"] == port and r["pin"] == pin + 1 and r["closed"] == closed:
                    key = (port, pin, closed, r["action"])
                    now = time.monotonic()
                    if now - self._last_fire.get(key, 0) < self.debounce:
                        continue
                    self._last_fire[key] = now
                    self.events += 1
                    self.emit(Cue(action=r["action"], break_id=r["break_id"], category=r["category"],
                                  duration=float(r["duration"]) if r["duration"] else None,
                                  raw=f"gpio {port}.{pin + 1} {'closed' if closed else 'open'}",
                                  source="gpio"))

    def status(self) -> dict:
        return {"host": f"{self.host}:{self.port}", "connected": self.connected,
                "states": self.states, "events": self.events, "last_error": self.last_error}
