"""Program output: Livewire / AES67 RTP sender, and the clock that paces playout.

The sender is the station's master clock: it asks the mixer for one packet of audio
every packet time, so playout runs in real time whether or not Livewire is on.

Livewire channel N is the multicast group 239.192.(N / 256).(N % 256), RTP on UDP
5004, 48 kHz stereo, 24-bit (L24) by default, payload type 96. Packet time is a
setting, and must match what the receiving devices expect:

  1 ms     AES67 (48 samples). Livewire+ AES67 devices and the Axia IP driver take it.
  5 ms     a 240-sample "standard" stream, the gentlest on a busy server.
  0.25 ms  Livestream (12 samples). Needs a quiet, dedicated server: Python's timer
           jitter is close to what Livestream receivers tolerate.

Clock: Livewire and AES67 devices all run off one plant clock. A sender on its own
clock (the server's, NTP-disciplined) drifts from it by a few ppm, so a receiver now
and then repeats or drops a sample. "follow" fixes that without PTP: it listens to
another Livewire channel on the plant (any source that's always on, e.g. a console
program bus), measures that stream's real sample rate against this server's clock,
and sends at exactly that rate.

SAP: optionally announces the stream (SDP on 239.255.255.255:9875) so AES67 devices
that browse SAP list it by name.
"""
from __future__ import annotations

import logging
import random
import socket
import struct
import sys
import threading
import time
from collections import deque

import numpy as np

from marketcast.source import livewire_address

log = logging.getLogger("onair.livewire")

SR = 48000


def to_l24(block: np.ndarray) -> bytes:
    """float32 (n, 2) -> interleaved big-endian 24-bit."""
    v = np.clip(block, -1.0, 0.99999988).reshape(-1)
    i = np.round(v * 8388607.0).astype(">i4")
    return i.view(np.uint8).reshape(-1, 4)[:, 1:].tobytes()


def to_l16(block: np.ndarray) -> bytes:
    v = np.clip(block, -1.0, 0.99996948).reshape(-1)
    return np.round(v * 32767.0).astype(">i2").tobytes()


def destination(cfg: dict) -> tuple[str, int]:
    addr = (cfg.get("address") or "").strip()
    port = int(cfg.get("port") or 5004)
    if addr:
        if ":" in addr:
            addr, p = addr.rsplit(":", 1)
            port = int(p)
        return addr, port
    return livewire_address(int(cfg.get("channel") or 0)), port


class ClockFollower:
    """Measures another RTP stream's sample rate against our monotonic clock."""

    def __init__(self, group: str, port: int, iface: str):
        self.group, self.port, self.iface = group, port, iface
        self.points: deque = deque(maxlen=4000)      # (local seconds, rtp samples, unwrapped)
        self.ratio = 1.0
        self.packets = 0
        self.error = None
        self.locked = False
        self.stop = threading.Event()
        self._last_ts = None
        self._unwrap = 0
        threading.Thread(target=self._run, daemon=True, name="clock-follow").start()

    def _sock(self) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        multicast = 224 <= int(self.group.split(".")[0]) <= 239
        s.bind(("" if multicast or self.iface == "0.0.0.0" else self.iface, self.port))
        if multicast:
            if sys.platform.startswith("linux"):
                try:
                    s.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_MULTICAST_ALL", 49), 0)
                except OSError:
                    pass
            mreq = socket.inet_aton(self.group) + socket.inet_aton(self.iface or "0.0.0.0")
            s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        s.settimeout(2.0)
        return s

    def _run(self):
        while not self.stop.is_set():
            try:
                s = self._sock()
                self.error = None
                last_fit = 0.0
                while not self.stop.is_set():
                    try:
                        data, _ = s.recvfrom(2048)
                    except socket.timeout:
                        self.error = f"no clock reference packets on {self.group}:{self.port}"
                        self.locked = False
                        continue
                    if len(data) < 12 or data[0] >> 6 != 2:
                        continue
                    now = time.perf_counter()
                    ts = struct.unpack("!I", data[4:8])[0]
                    if self._last_ts is not None and ts < self._last_ts and self._last_ts - ts > 1 << 31:
                        self._unwrap += 1 << 32
                    self._last_ts = ts
                    self.points.append((now, ts + self._unwrap))
                    self.packets += 1
                    self.error = None
                    if now - last_fit > 1.0 and len(self.points) > 200:
                        last_fit = now
                        self._fit()
            except OSError as e:
                self.error = f"can't receive the clock reference {self.group}:{self.port}: {e.strerror or e}"
                self.locked = False
                self.stop.wait(5)

    def _fit(self):
        pts = np.array(self.points, dtype=np.float64)
        t = pts[:, 0] - pts[0, 0]
        s = pts[:, 1] - pts[0, 1]
        if t[-1] < 5:
            return
        slope = np.polyfit(t, s, 1)[0]                  # reference samples per local second
        r = slope / SR
        if abs(r - 1) > 0.001:                          # >1000 ppm: not a 48 kHz stream, or a jump
            self.error = f"clock reference runs at {slope:.0f} Hz, not 48 kHz; ignoring it"
            self.locked = False
            return
        self.ratio = 0.8 * self.ratio + 0.2 * r if self.locked else r
        self.locked = True

    @property
    def ppm(self) -> float:
        return (self.ratio - 1) * 1e6


class Output:
    """Paces playout in real time and (optionally) sends it as RTP."""

    def __init__(self, cfg: dict, pull, monitor=None, tap=None):
        self.cfg = dict(cfg)
        self.pull = pull                    # pull(n) -> float32 (n, 2)
        self.monitor = monitor
        self.tap = tap                      # tap(block): another consumer of the program (Icecast)
        self.stop = threading.Event()
        self.packets = 0
        self.late = 0                       # packets sent > 20 ms late (server too busy)
        self.resyncs = 0
        self.error = None
        self.follower = None
        self.dest = None
        self._sock = None
        self._thread = None

    # ------------------------------------------------------------ setup
    def _open(self):
        c = self.cfg
        if not c.get("livewire"):
            return None
        group, port = destination(c)
        self.dest = (group, port)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        iface = c.get("interface") or "0.0.0.0"
        try:
            if 224 <= int(group.split(".")[0]) <= 239:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, int(c.get("ttl") or 15))
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
                if iface != "0.0.0.0":
                    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(iface))
            try:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, int(c.get("dscp", 34)) << 2)
            except OSError:
                pass
            if iface != "0.0.0.0":
                s.bind((iface, 0))
        except OSError as e:
            s.close()
            raise OSError(f"can't send Livewire from interface {iface} ({e.strerror or e}): it must be this "
                          f"server's IP address on the Livewire network, and the container needs host networking") from e
        log.info("Livewire out: %s:%d, %s ms packets, L%d, from %s", group, port, c.get("packet_ms"),
                 int(c.get("bits") or 24), iface)
        return s

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True, name="output")
        self._thread.start()
        c = self.cfg
        if c.get("livewire") and c.get("clock") == "follow":
            addr = (c.get("follow_address") or "").strip()
            if not addr and c.get("follow_channel"):
                addr = livewire_address(int(c["follow_channel"]))
            if addr:
                g, _, p = addr.partition(":")
                self.follower = ClockFollower(g, int(p or 5004), c.get("interface") or "0.0.0.0")
        if c.get("livewire") and c.get("sap"):
            threading.Thread(target=self._sap, daemon=True, name="sap").start()

    def close(self):
        self.stop.set()
        if self.follower:
            self.follower.stop.set()
        if self._thread:
            self._thread.join(2)

    # ------------------------------------------------------------ sending
    def _run(self):
        c = self.cfg
        pms = float(c.get("packet_ms") or 1.0)
        spp = max(1, int(round(pms * SR / 1000)))
        bits = int(c.get("bits") or 24)
        enc = to_l24 if bits == 24 else to_l16
        gain = 10 ** (float(c.get("level_db") or 0) / 20)
        try:
            self._sock = self._open()
        except (OSError, ValueError) as e:
            self.error = str(e)
            log.error("%s", e)
            self._sock = None
        seq = random.randrange(1 << 16)
        ts = random.randrange(1 << 32)
        ssrc = random.randrange(1 << 32)
        hdr = struct.Struct("!BBHII")
        period = spp / SR
        nxt = time.perf_counter()
        while not self.stop.is_set():
            now = time.perf_counter()
            if now < nxt:
                wait = nxt - now
                if wait > 0.0004:                             # sleep most of the gap...
                    time.sleep(wait - 0.00025)
                    continue
                while time.perf_counter() < nxt:              # ...and spin the last quarter-millisecond
                    pass
            ratio = self.follower.ratio if self.follower and self.follower.locked else 1.0
            period = spp / (SR * ratio)
            due = 1 + int((time.perf_counter() - nxt) / period)
            if due > 200:                                     # stalled (> 200 packets): start over, don't burst
                self.resyncs += 1
                nxt = time.perf_counter()
                due = 1
            n = min(due, 8)                                   # catching up after a hiccup: a few at once
            block = self.pull(spp * n)
            if gain != 1.0:
                block = block * gain
            if self.monitor:
                self.monitor.feed(block)
            if self.tap:
                try:
                    self.tap(block)
                except Exception:  # noqa: BLE001 - never stop the output for a side feed
                    log.exception("output tap")
            if self._sock:
                for k in range(n):
                    payload = enc(block[k * spp:(k + 1) * spp])
                    try:
                        self._sock.sendto(hdr.pack(0x80, 96, seq, ts, ssrc) + payload, self.dest)
                    except OSError as e:
                        if self.error is None:
                            log.error("Livewire send failed: %s", e)
                        self.error = f"sending to {self.dest[0]}:{self.dest[1]} failed: {e.strerror or e}"
                    seq = (seq + 1) & 0xFFFF
                    ts = (ts + spp) & 0xFFFFFFFF
                    self.packets += 1
            if time.perf_counter() - nxt > 0.02:
                self.late += 1
            nxt += period * n

    # ------------------------------------------------------------ SAP / SDP
    def sdp(self, name: str = "On Air") -> str:
        c = self.cfg
        group, port = self.dest or destination(c)
        src = c.get("interface") if c.get("interface") not in (None, "", "0.0.0.0") else _local_ip()
        bits = int(c.get("bits") or 24)
        sess = abs(hash((group, port))) % 10 ** 9
        return ("v=0\r\n"
                f"o=- {sess} 1 IN IP4 {src}\r\n"
                f"s={name}\r\n"
                f"c=IN IP4 {group}/{int(c.get('ttl') or 15)}\r\n"
                "t=0 0\r\n"
                f"m=audio {port} RTP/AVP 96\r\n"
                f"a=rtpmap:96 L{bits}/48000/2\r\n"
                f"a=ptime:{float(c.get('packet_ms') or 1):g}\r\n"
                "a=recvonly\r\n"
                "a=ts-refclk:local\r\n"
                "a=mediaclk:direct=0\r\n")

    def _sap(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 15)
        iface = self.cfg.get("interface") or "0.0.0.0"
        if iface != "0.0.0.0":
            try:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(iface))
            except OSError:
                pass
        src = iface if iface != "0.0.0.0" else _local_ip()
        msg_id = random.randrange(1 << 16)
        while not self.stop.wait(0 if not self.packets else 30):
            body = self.sdp(self.cfg.get("name") or "On Air").encode()
            pkt = bytes([0x20, 0]) + struct.pack("!H", msg_id) + socket.inet_aton(src) + b"application/sdp\x00" + body
            try:
                s.sendto(pkt, ("239.255.255.255", 9875))
            except OSError as e:
                log.debug("SAP send failed: %s", e)
            if not self.packets:
                self.stop.wait(1)

    def status(self) -> dict:
        c = self.cfg
        st = {"livewire": bool(c.get("livewire")), "packets": self.packets, "late": self.late,
              "resyncs": self.resyncs, "error": self.error, "packet_ms": c.get("packet_ms"),
              "bits": int(c.get("bits") or 24), "clock": c.get("clock") or "system"}
        if c.get("livewire"):
            try:
                g, p = self.dest or destination(c)
                st["destination"] = f"{g}:{p}"
            except ValueError as e:
                st["error"] = str(e)
            st["channel"] = None if c.get("address") else c.get("channel")
        if self.follower:
            f = self.follower
            st["follow"] = {"locked": f.locked, "ppm": round(f.ppm, 2), "packets": f.packets, "error": f.error,
                            "reference": f"{f.group}:{f.port}"}
        return st


def _local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("239.192.0.1", 5004))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "0.0.0.0"

