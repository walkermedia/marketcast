"""A stand-in Icecast server that receives source streams, for testing Icecast output.

    python tools/fake_icecast_ingest.py --port 18100 --password hackme --out ./ingest

Accepts what a real Icecast 2.4 accepts from a source client: `PUT /<mount>` with
`Expect: 100-continue` (or legacy `SOURCE /<mount>`), Basic auth as `source:<password>`.
Each mount's audio is appended to <out>/<mount>.<ext>, and every
`GET /admin/metadata?mount=..&mode=updinfo&song=..` is logged to <out>/metadata.log.
"""
from __future__ import annotations

import argparse
import base64
import os
import socketserver
import threading
import time
import urllib.parse

EXT = {"audio/mpeg": "mp3", "audio/aac": "aac", "audio/aacp": "aac", "audio/ogg": "ogg", "application/ogg": "ogg"}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18100)
    ap.add_argument("--password", default="hackme")
    ap.add_argument("--out", default="ingest")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    busy: set[str] = set()
    lock = threading.Lock()
    good = "Basic " + base64.b64encode(f"source:{args.password}".encode()).decode()

    class Handler(socketserver.StreamRequestHandler):
        def reply(self, line: str, body: bytes = b"") -> None:
            self.wfile.write(f"HTTP/1.0 {line}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)

        def handle(self) -> None:
            head = self.rfile.readline().decode("latin-1").strip()
            headers = {}
            while True:
                line = self.rfile.readline().decode("latin-1")
                if line in ("\r\n", "\n", ""):
                    break
                k, _, v = line.partition(":")
                headers[k.strip().lower()] = v.strip()
            try:
                method, target, _ = head.split(" ", 2)
            except ValueError:
                return
            url = urllib.parse.urlsplit(target)
            if headers.get("authorization") != good:
                print(f"401 {method} {url.path}", flush=True)
                return self.reply("401 Unauthorized")
            if method == "GET" and url.path == "/admin/metadata":
                q = urllib.parse.parse_qs(url.query)
                with open(os.path.join(args.out, "metadata.log"), "a", encoding="utf-8") as f:
                    f.write(f"{time.time():.1f}\t{q.get('mount', [''])[0]}\t{q.get('song', [''])[0]}\n")
                return self.reply("200 OK", b"<?xml version=\"1.0\"?><iceresponse><message>Metadata update successful"
                                             b"</message><return>1</return></iceresponse>")
            if method not in ("PUT", "SOURCE"):
                return self.reply("405 Method Not Allowed")
            mount = url.path
            with lock:
                if mount in busy:
                    print(f"403 {mount} already in use", flush=True)
                    return self.reply("403 Mountpoint in use")
                busy.add(mount)
            try:
                if headers.get("expect", "").lower() == "100-continue":
                    self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                else:
                    self.wfile.write(b"HTTP/1.0 200 OK\r\n\r\n")
                self.wfile.flush()
                ext = EXT.get(headers.get("content-type", ""), "bin")
                path = os.path.join(args.out, mount.strip("/").replace("/", "_") + "." + ext)
                print(f"source connected {mount} ({headers.get('content-type')}, ice-name="
                      f"{headers.get('ice-name')!r})", flush=True)
                n = 0
                with open(path, "ab") as f:
                    while True:
                        chunk = self.request.recv(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                        n += len(chunk)
                print(f"source disconnected {mount} after {n} bytes", flush=True)
            finally:
                with lock:
                    busy.discard(mount)

    socketserver.ThreadingTCPServer.allow_reuse_address = True
    with socketserver.ThreadingTCPServer((args.host, args.port), Handler) as srv:
        srv.daemon_threads = True
        print(f"fake icecast ingest on {args.host}:{args.port} -> {args.out}", flush=True)
        srv.serve_forever()


if __name__ == "__main__":
    main()
