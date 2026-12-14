"""A tiny Icecast-compatible test server that loops an MP3 and injects cue
metadata on a schedule, so you can exercise marketcast without the real network.

  python tools/fake_icecast.py --file network.mp3 --bitrate 128 --port 8000 \
      --cues "10:LINER;20:LEGAL_ID;30:BREAK_START id=A dur=20;50:BREAK_END" --period 70

Each cue is "<seconds into the cycle>:<StreamTitle>". Two seconds after each
cue the title reverts to --title so the next identical cue is seen as new.
"""
from __future__ import annotations

import argparse
import base64
import socketserver
import time


def parse_cues(spec: str):
    out = []
    for part in filter(None, (p.strip() for p in spec.split(";"))):
        t, _, title = part.partition(":")
        out.append((float(t), title.strip()))
    return sorted(out)


def title_at(t: float, cues, period: float, default: str) -> str:
    if period > 0:
        t = t % period
    for ct, title in cues:
        if ct <= t < ct + 2.0:
            return title
    return default


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True, help="CBR MP3 to loop")
    ap.add_argument("--bitrate", type=int, default=128, help="kbps of the MP3 (for pacing)")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--metaint", type=int, default=8192)
    ap.add_argument("--cues", default="")
    ap.add_argument("--period", type=float, default=0, help="repeat the cue script every N seconds (0 = once)")
    ap.add_argument("--title", default="ChannelQ - Now Playing")
    ap.add_argument("--user", help="require listener sign-in (HTTP Basic) with this username...")
    ap.add_argument("--password", default="", help="...and this password")
    args = ap.parse_args()

    with open(args.file, "rb") as f:
        audio = f.read()
    bps = args.bitrate * 125
    cues = parse_cues(args.cues)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            req = b""
            while not req.endswith(b"\r\n\r\n"):
                b = self.rfile.readline()
                if not b:
                    return
                req += b
            if args.user is not None:
                want = "Basic " + base64.b64encode(f"{args.user}:{args.password}".encode()).decode()
                got = next((ln.split(":", 1)[1].strip() for ln in req.decode("latin-1").split("\r\n")
                            if ln.lower().startswith("authorization:")), None)
                if got != want:
                    print(f"refused {self.client_address}: {'wrong' if got else 'no'} credentials", flush=True)
                    self.wfile.write(b"HTTP/1.0 401 Authentication Required\r\n"
                                     b"WWW-Authenticate: Basic realm=\"Icecast2 Server\"\r\n\r\n")
                    return
            want_meta = b"icy-metadata: 1" in req.lower()
            hdr = ["HTTP/1.0 200 OK", "Content-Type: audio/mpeg", f"icy-br: {args.bitrate}",
                   "icy-name: fake ChannelQ"]
            if want_meta:
                hdr.append(f"icy-metaint: {args.metaint}")
            self.wfile.write(("\r\n".join(hdr) + "\r\n\r\n").encode())
            print(f"client connected from {self.client_address} (metadata={want_meta})", flush=True)
            sent = 0  # audio bytes sent to this client
            pos = 0
            since_meta = 0
            last_title = None
            start = time.monotonic() - 2.0  # 2 s burst on connect, like Icecast
            chunk = 2048
            try:
                while True:
                    due = start + sent / bps
                    delay = due - time.monotonic()
                    if delay > 0:
                        time.sleep(delay)
                    n = min(chunk, len(audio) - pos)
                    if want_meta:
                        n = min(n, args.metaint - since_meta)
                    self.wfile.write(audio[pos:pos + n])
                    pos = (pos + n) % len(audio)
                    sent += n
                    since_meta += n
                    if want_meta and since_meta == args.metaint:
                        since_meta = 0
                        title = title_at(sent / bps, cues, args.period, args.title)
                        if title != last_title:
                            payload = f"StreamTitle='{title}';".encode()
                            payload += b"\0" * (-len(payload) % 16)
                            self.wfile.write(bytes([len(payload) // 16]) + payload)
                            print(f"[{sent / bps:7.2f}s] StreamTitle={title!r}", flush=True)
                            last_title = title
                        else:
                            self.wfile.write(b"\0")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                print("client gone", flush=True)

    socketserver.ThreadingTCPServer.allow_reuse_address = True
    with socketserver.ThreadingTCPServer(("0.0.0.0", args.port), Handler) as srv:
        print(f"fake icecast on :{args.port}, {len(cues)} cues, period {args.period}s", flush=True)
        srv.serve_forever()


if __name__ == "__main__":
    main()
