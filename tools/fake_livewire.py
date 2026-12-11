"""Fake satellite receiver for testing: a Livewire/AES67 RTP sender (L24 sine)
plus an LWRP GPIO node that operates "relays" on a script.

  python tools/fake_livewire.py --dest 239.192.4.210:5004 --gpio-port 93 \
      --relays "8:1.3:pulse;16:1.2:pulse;24:1.1:close;36:1.1:open" --drift-ppm 300 --loss 0.005

Relay script items are "<seconds>:<port>.<pin>:close|open|pulse" (pulse = 500 ms closure).
"""
from __future__ import annotations

import argparse
import random
import socket
import struct
import threading
import time

import numpy as np

SR = 48000


class GpioNode:
    def __init__(self, port: int, ports: int = 4):
        self.state = {p: list("hhhhh") for p in range(1, ports + 1)}
        self.clients: list[socket.socket] = []
        self.lock = threading.Lock()
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("0.0.0.0", port))
        srv.listen()
        threading.Thread(target=self._accept, args=(srv,), daemon=True).start()

    def _line(self, p: int) -> bytes:
        return f"GPI {p} {''.join(self.state[p])}\n".encode()

    def _accept(self, srv):
        while True:
            c, addr = srv.accept()
            print(f"gpio client {addr}", flush=True)
            threading.Thread(target=self._client, args=(c,), daemon=True).start()

    def _client(self, c: socket.socket):
        buf = b""
        while True:
            try:
                d = c.recv(1024)
            except OSError:
                break
            if not d:
                break
            buf += d
            *lines, buf = buf.split(b"\n")
            for ln in lines:
                cmd = ln.strip().upper()
                if cmd == b"ADD GPI":
                    with self.lock:
                        self.clients.append(c)
                elif cmd == b"GPI":
                    with self.lock:
                        for p in self.state:
                            c.sendall(self._line(p))
                elif cmd == b"VER":
                    c.sendall(b"VER LWRP:1.4 DEVN:\"fake GPIO\"\n")
        with self.lock:
            if c in self.clients:
                self.clients.remove(c)

    def set(self, port: int, pin: int, closed: bool):
        with self.lock:
            self.state[port][pin - 1] = "l" if closed else "h"
            line = self._line(port)
            for c in list(self.clients):
                try:
                    c.sendall(line)
                except OSError:
                    self.clients.remove(c)
        print(f"[{time.strftime('%X')}] relay {port}.{pin} {'CLOSED' if closed else 'open'}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dest", default="239.192.4.210:5004", help="group:port (or unicast ip:port)")
    ap.add_argument("--iface", default="", help="local IP to send multicast from")
    ap.add_argument("--freq", type=float, default=440)
    ap.add_argument("--ptime-ms", type=float, default=5, help="packet time (Livewire standard = 5)")
    ap.add_argument("--drift-ppm", type=float, default=0, help="sender clock error vs. real time")
    ap.add_argument("--loss", type=float, default=0, help="packet loss probability")
    ap.add_argument("--gpio-port", type=int, default=0, help="run an LWRP GPIO node on this TCP port")
    ap.add_argument("--relays", default="")
    ap.add_argument("--start-delay", type=float, default=0, help="relay script clock starts after N s")
    args = ap.parse_args()

    host, port = args.dest.rsplit(":", 1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    if args.iface:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(args.iface))

    if args.gpio_port:
        node = GpioNode(args.gpio_port)
        events = []
        for item in filter(None, (x.strip() for x in args.relays.split(";"))):
            t, pp, what = item.split(":")
            p, pin = (int(x) for x in pp.split("."))
            t = float(t) + args.start_delay
            if what == "pulse":
                events += [(t, p, pin, True), (t + 0.5, p, pin, False)]
            else:
                events.append((t, p, pin, what == "close"))
        t0 = time.monotonic()

        def run_relays():
            for t, p, pin, closed in sorted(events):
                time.sleep(max(0, t0 + t - time.monotonic()))
                node.set(p, pin, closed)
        threading.Thread(target=run_relays, daemon=True).start()

    frames = int(SR * args.ptime_ms / 1000)
    rate = SR * (1 + args.drift_ppm / 1e6)
    seq, ts, phase = random.randint(0, 65535), random.randint(0, 2**31), 0
    ssrc = random.randint(0, 2**32 - 1)
    start = time.monotonic()
    sent = 0
    print(f"sending L24 {args.freq} Hz to {host}:{port}, {frames} samples/packet", flush=True)
    while True:
        due = start + sent / rate
        d = due - time.monotonic()
        if d > 0:
            time.sleep(d)
        n = np.arange(phase, phase + frames)
        x = (0.4 * np.sin(2 * np.pi * args.freq * n / SR) * 8388607).astype(np.int32)
        st = np.repeat(x, 2)
        b = np.empty((len(st), 3), np.uint8)
        b[:, 0], b[:, 1], b[:, 2] = (st >> 16) & 255, (st >> 8) & 255, st & 255
        pkt = struct.pack("!BBHII", 0x80, 97, seq, ts & 0xFFFFFFFF, ssrc) + b.tobytes()
        if random.random() >= args.loss:
            sock.sendto(pkt, (host, int(port)))
        seq = (seq + 1) & 0xFFFF
        ts += frames
        phase += frames
        sent += frames


if __name__ == "__main__":
    main()
