"""Relay / automation cues as raw UDP messages.

Many receivers, codecs and automation boxes (an Audiocaster, for example) can send a
short UDP message to an IP and port when a relay closes or an event fires. marketcast
listens on a UDP port and maps each message to an action:

  udp:
    port: 5005                 # listen on this UDP port (inside the container)
    bind: 0.0.0.0
    allow: [10.10.1.60]        # optional: only accept messages from these senders
    debounce_ms: 250           # the same message repeated within this window counts once
    map:                       # first match wins; matched against each line of the message
      - { match: '^BREAK',   action: break_start, duration: 120 }
      - { match: '^REJOIN',  action: break_end }
      - { match: 'LEGAL ?ID', action: legal_id }
      - { hex: 'FF0102',     action: liner }   # binary payloads: match the hex bytes

`match` is a regular expression (case-insensitive unless ignore_case: false). Its named
groups break_id / duration / category, or tokens like id=B dur=90 cat=weather in the
message, fill in the cue, as with stream metadata. A rule's own duration / break_id /
category win over the message.

The last messages received (matched or not) are kept for the status page, so the rules
can be written from what the device actually sends.
"""
from __future__ import annotations

import collections
import ipaddress
import logging
import re
import socket
import threading
import time

from .triggers import _KV_RX, ACTIONS, Cue, pick

log = logging.getLogger(__name__)


def compile_rules(rules: list[dict] | None) -> list[dict]:
    out = []
    for i, r in enumerate(rules or [], 1):
        if not isinstance(r, dict):
            raise ValueError(f"udp map rule {i}: must be a mapping")
        if r.get("action") not in ACTIONS:
            raise ValueError(f"udp map rule {i}: unknown action {r.get('action')!r}; expected one of {sorted(ACTIONS)}")
        rx = hexpat = None
        if r.get("hex") not in (None, ""):
            hexpat = re.sub(r"[\s:,-]|0x", "", str(r["hex"]), flags=re.I).lower()
            if not hexpat or not re.fullmatch(r"(?:[0-9a-f]{2})+", hexpat):
                raise ValueError(f"udp map rule {i}: hex {r['hex']!r} must be pairs of hex digits, e.g. 'FF 01 02'")
        elif r.get("match") not in (None, ""):
            try:
                rx = re.compile(str(r["match"]), 0 if r.get("ignore_case") is False else re.IGNORECASE)
            except re.error as e:
                raise ValueError(f"udp map rule {i}: bad pattern {r['match']!r}: {e}") from None
        else:
            raise ValueError(f"udp map rule {i}: needs match (text) or hex (bytes)")
        dur = r.get("duration")
        if dur not in (None, ""):
            try:
                dur = float(dur)
            except (TypeError, ValueError):
                raise ValueError(f"udp map rule {i}: duration must be seconds") from None
            if dur <= 0:
                raise ValueError(f"udp map rule {i}: duration must be more than 0")
        else:
            dur = None
        out.append({"rx": rx, "hex": hexpat, "action": r["action"], "duration": dur,
                    "break_id": r.get("break_id"), "category": r.get("category")})
    return out


def parse_allow(allow) -> list:
    nets = []
    for a in ([allow] if isinstance(allow, str) else (allow or [])):
        try:
            nets.append(ipaddress.ip_network(str(a).strip(), strict=False))
        except ValueError:
            raise ValueError(f"udp allow: {a!r} is not an IP address or network") from None
    return nets


def _text(payload: bytes) -> str:
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return payload.decode("latin-1")


def _show(payload: bytes) -> str:
    """Printable form for the status page: text if it is text, hex otherwise."""
    t = _text(payload)
    if all(c.isprintable() or c in "\r\n\t" for c in t):
        return t.strip()
    return "hex " + payload.hex(" ").upper()


class UdpCues:
    def __init__(self, cfg: dict, emit):
        self.port = int(cfg["port"])
        if not 0 < self.port < 65536:
            raise ValueError(f"udp port {self.port} is not a port number")
        self.bind = cfg.get("bind") or "0.0.0.0"
        self.emit = emit
        self.sock = None
        self.listening = False
        self.last_error = None
        self.received = 0
        self.events = 0
        self.ignored = 0
        self.recent: collections.deque = collections.deque(maxlen=20)
        self._last_fire: dict[tuple, float] = {}
        self.set_rules(cfg)
        self.stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="udp-cues")

    def set_rules(self, cfg: dict) -> None:
        """Swap the rules, allow list and debounce (safe while running)."""
        rules = compile_rules(cfg.get("map"))
        allow = parse_allow(cfg.get("allow"))
        self.rules, self.allow = rules, allow
        self.debounce = float(cfg.get("debounce_ms", 250)) / 1000.0

    def start(self) -> None:
        self._thread.start()

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    s.bind((self.bind, self.port))
                    s.settimeout(1.0)
                    self.sock, self.listening, self.last_error = s, True, None
                    log.info("udp cues: listening on %s:%d", self.bind, self.port)
                    while not self.stop.is_set():
                        try:
                            data, addr = s.recvfrom(65535)
                        except socket.timeout:
                            continue
                        self.handle(data, addr[0])
            except OSError as e:
                self.last_error = f"can't listen on UDP {self.bind}:{self.port}: {e.strerror or e}"
                log.error("udp cues: %s", self.last_error)
            self.listening = False
            self.stop.wait(5)

    def handle(self, payload: bytes, sender: str) -> list[str]:
        """One datagram -> zero or more cues (one per matching line). Returns the actions fired."""
        self.received += 1
        entry = {"at": time.time(), "from": sender, "message": _show(payload)[:200], "actions": []}
        self.recent.appendleft(entry)
        if self.allow:
            try:
                ip = ipaddress.ip_address(sender)
            except ValueError:
                ip = None
            if ip is None or not any(ip in n for n in self.allow):
                self.ignored += 1
                entry["ignored"] = "sender not in allow list"
                return []
        lines = [ln.strip() for ln in re.split(r"[\r\n\0]+", _text(payload)) if ln.strip()] or [""]
        fired = []
        hexed = payload.hex()
        for line in lines:
            hit = pick([(r["action"], r) for r in self.rules
                        if (r["hex"] and r["hex"] in hexed) or (r["rx"] and r["rx"].search(line))])
            if hit is None:
                continue
            rule = hit[1]
            key = (rule["action"], line if not rule["hex"] else rule["hex"])
            now = time.monotonic()
            if now - self._last_fire.get(key, 0) < self.debounce:
                continue
            self._last_fire[key] = now
            m = rule["rx"].search(line) if rule["rx"] else None
            g = m.groupdict() if m else {}
            kv = {k.lower(): v for k, v in _KV_RX.findall(line)}
            dur = rule["duration"]
            if dur is None:
                try:
                    d = g.get("duration") or kv.get("dur") or kv.get("duration")
                    dur = float(d) if d else None
                except ValueError:
                    dur = None
            self.events += 1
            fired.append(rule["action"])
            self.emit(Cue(action=rule["action"],
                          break_id=rule["break_id"] or g.get("break_id") or kv.get("id"),
                          category=rule["category"] or g.get("category") or kv.get("cat") or kv.get("category"),
                          duration=dur, raw=f"udp {sender}: {_show(payload)[:80]}", source="udp"))
            if rule["hex"]:
                break  # a hex rule matches the whole datagram once, not per line
        entry["actions"] = fired
        return fired

    def status(self) -> dict:
        return {"listen": f"{self.bind}:{self.port}", "listening": self.listening, "error": self.last_error,
                "received": self.received, "events": self.events, "ignored": self.ignored,
                "recent": list(self.recent)}
