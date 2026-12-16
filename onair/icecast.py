"""Icecast output: the program as an MP3, AAC or Opus stream to an Icecast (or Shoutcast 2 /
compatible) server, as a source client. ffmpeg encodes and sends; onair feeds it PCM.

It never holds up playout: the output thread hands blocks to a 5-second buffer and carries on;
if the server is slow or down, the oldest audio is dropped. A lost connection is retried with
backoff (2 s doubling to 30 s). For MP3 and AAC streams the song now playing is sent to the
server as stream metadata ("Artist - Title"). Optional processing (onair.processing) runs here
when it's set to process the stream only.
"""
from __future__ import annotations

import base64
import collections
import json
import logging
import subprocess
import threading
import time
import urllib.parse
import urllib.request

import numpy as np

from marketcast.audio import FFMPEG

from .processing import Processor

log = logging.getLogger("onair.icecast")

SR = 48000
BUFFER_S = 5.0
FORMATS = {   # format: (ffmpeg codec args, muxer, content type, sends metadata)
    "mp3": (["-c:a", "libmp3lame", "-ar", "44100"], "mp3", "audio/mpeg", True),
    "aac": (["-c:a", "aac", "-ar", "44100"], "adts", "audio/aac", True),
    "opus": (["-c:a", "libopus", "-ar", "48000"], "ogg", "audio/ogg", False),
}
BITRATES = (32, 48, 64, 96, 128, 160, 192, 256, 320)
DEFAULTS = {"on": False, "host": "", "port": 8000, "mount": "/onair", "user": "source", "password": "",
            "tls": False, "format": "mp3", "bitrate": 128, "name": "", "description": "", "genre": "",
            "url": "", "public": False, "metadata": True}


def validate(c: dict) -> None:
    if c.get("format", "mp3") not in FORMATS:
        raise ValueError("stream format must be mp3, aac or opus")
    if int(c.get("bitrate", 128)) not in BITRATES:
        raise ValueError(f"stream bitrate must be one of {', '.join(map(str, BITRATES))} kbps")
    if not 1 <= int(c.get("port", 8000)) <= 65535:
        raise ValueError("Icecast port must be 1-65535")
    m = c.get("mount", "/onair")
    if not m.startswith("/") or any(ch in m for ch in " ?#\\") or len(m) < 2:
        raise ValueError("the mount point must start with / and have no spaces, e.g. /wtic")
    h = (c.get("host") or "").strip()
    if c.get("on") and not h:
        raise ValueError("give the Icecast server's host name or address")
    if any(ch in h for ch in "/:@ ") and not h.startswith("["):
        raise ValueError("the Icecast host is just a name or address, without http:// or a port")


class IcecastOut:
    def __init__(self, cfg: dict, station_name: str = "", now_playing=None, processing: dict | None = None):
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.name = self.cfg.get("name") or station_name or "onair"
        self.now_playing = now_playing                  # () -> "Artist - Title" or None
        self.proc_cfg = processing
        self.processor = Processor(processing) if processing else None
        self.stop = threading.Event()
        self.cv = threading.Condition()
        self.buf: collections.deque = collections.deque()
        self.buf_frames = 0
        self.dropped = 0                                # frames dropped because the server couldn't keep up
        self.proc = None
        self.connected_at = None
        self.error = None
        self.reconnects = 0
        self.sent = 0                                   # PCM bytes handed to the encoder this connection
        self.total_sent = 0
        self.listeners = None
        self.title = None
        self._threads: list[threading.Thread] = []

    # ------------------------------------------------------------ feeding (output thread)
    def feed(self, block: np.ndarray) -> None:
        with self.cv:
            self.buf.append(block)
            self.buf_frames += block.shape[0]
            while self.buf_frames > BUFFER_S * SR:
                old = self.buf.popleft()
                self.buf_frames -= old.shape[0]
                self.dropped += old.shape[0]
            self.cv.notify()

    def _take(self, n: int, timeout: float) -> np.ndarray | None:
        with self.cv:
            end = time.monotonic() + timeout
            while self.buf_frames < n and not self.stop.is_set():
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self.cv.wait(left)
            if self.stop.is_set():
                return None
            out = np.concatenate(list(self.buf)) if len(self.buf) > 1 else self.buf[0]
            self.buf.clear()
            self.buf_frames = 0
            return out

    # ------------------------------------------------------------ connection
    @property
    def where(self) -> str:
        c = self.cfg
        return f"{'https' if c.get('tls') else 'http'}://{c['host']}:{int(c['port'])}{c['mount']}"

    def command(self) -> list[str]:
        c = self.cfg
        codec, mux, ctype, _ = FORMATS[c.get("format") or "mp3"]
        user = urllib.parse.quote(c.get("user") or "source", safe="")
        url = f"icecast://{user}@{c['host']}:{int(c['port'])}{c['mount']}"
        cmd = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error",
               "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "pipe:0",
               *codec, "-b:a", f"{int(c.get('bitrate') or 128)}k", "-ac", "2",
               "-content_type", ctype, "-ice_name", self.name, "-ice_public", "1" if c.get("public") else "0",
               "-password", c.get("password") or ""]
        for opt, key in (("-ice_description", "description"), ("-ice_genre", "genre"), ("-ice_url", "url")):
            if c.get(key):
                cmd += [opt, c[key]]
        if c.get("tls"):
            cmd += ["-tls", "1"]
        return cmd + ["-f", mux, url]

    def _connect(self):
        self.proc = subprocess.Popen(self.command(), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, bufsize=0)
        errs: collections.deque = collections.deque(maxlen=5)

        def read_err(p):
            for line in iter(p.stderr.readline, b""):
                errs.append(line.decode("utf-8", "replace").strip())
        threading.Thread(target=read_err, args=(self.proc,), daemon=True, name="icecast-err").start()
        return errs

    @staticmethod
    def explain(lines) -> str:
        msg = " ".join(lines) or "the connection closed"
        low = msg.lower()
        if "401" in low or "unauthorized" in low:
            return "the Icecast server refused the user name or password (401)"
        if "403" in low or "forbidden" in low:
            return "the Icecast server refused the mount point (403): it may be in use already, or not allowed"
        if "connection refused" in low:
            return "nothing is listening at that host and port (connection refused)"
        if "timed out" in low or "timeout" in low:
            return "the Icecast server didn't answer (timed out)"
        if "resolve" in low or "name or service" in low or "no address" in low:
            return "the Icecast host name couldn't be found"
        if any(k in low for k in ("-10054", "-104", "connection reset", "broken pipe", "-32", "end of file", "-10053")):
            return "the Icecast server dropped the connection; reconnecting"
        if "tls" in low or "ssl" in low or "handshake" in low:
            return "the secure (TLS) connection failed: check the port and the TLS setting"
        return msg[-300:]

    def _run(self):
        backoff = 2.0
        while not self.stop.is_set():
            self.sent = 0
            try:
                errs = self._connect()
            except OSError as e:
                self.error = f"couldn't start the encoder: {e}"
                self.stop.wait(30)
                continue
            started = time.monotonic()
            with self.cv:                                  # start from live audio, not a backlog
                self.buf.clear()
                self.buf_frames = 0
            while not self.stop.is_set() and self.proc.poll() is None:
                x = self._take(960, 0.5)
                if x is None:
                    continue
                if self.processor:
                    x = self.processor.process(x)
                try:
                    self.proc.stdin.write(np.ascontiguousarray(np.clip(x, -1, 1), dtype="<f4").tobytes())
                except (BrokenPipeError, OSError, ValueError):
                    break
                self.sent += x.shape[0] * 8
                self.total_sent += x.shape[0] * 8
                if self.connected_at is None and time.monotonic() - started > 2 and self.proc.poll() is None:
                    self.connected_at = time.time()
                    self.error = None
                    backoff = 2.0
                    self.title = None                     # send the title again on a new connection
                    log.info("Icecast: streaming to %s", self.where)
            p, self.proc = self.proc, None
            try:
                p.stdin.close()
            except OSError:
                pass
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()
            if self.stop.is_set():
                break
            time.sleep(0.1)                                # let the stderr reader finish
            was = self.connected_at
            self.connected_at = None
            self.error = self.explain(errs)
            self.reconnects += 1
            log.warning("Icecast %s: %s; trying again in %.0f s", self.where, self.error, backoff)
            if self.stop.wait(backoff):
                break
            backoff = 2.0 if was and time.time() - was > 60 else min(30.0, backoff * 2)

    # ------------------------------------------------------------ metadata and listeners
    def _auth(self) -> str:
        c = self.cfg
        tok = f"{c.get('user') or 'source'}:{c.get('password') or ''}".encode()
        return "Basic " + base64.b64encode(tok).decode()

    def _server(self) -> str:
        c = self.cfg
        return f"{'https' if c.get('tls') else 'http'}://{c['host']}:{int(c['port'])}"

    def send_title(self, title: str) -> None:
        q = urllib.parse.urlencode({"mount": self.cfg["mount"], "mode": "updinfo", "song": title, "charset": "UTF-8"})
        req = urllib.request.Request(f"{self._server()}/admin/metadata?{q}", headers={"Authorization": self._auth(),
                                                                                       "User-Agent": "onair"})
        urllib.request.urlopen(req, timeout=5).read()

    def _side(self):
        sends_meta = FORMATS[self.cfg.get("format") or "mp3"][3] and self.cfg.get("metadata", True)
        last_listeners = 0.0
        while not self.stop.wait(2):
            if not self.connected_at:
                continue
            if sends_meta and self.now_playing:
                try:
                    t = self.now_playing() or self.name
                except Exception:  # noqa: BLE001
                    t = None
                if t and t != self.title:
                    try:
                        self.send_title(t)
                        self.title = t
                    except Exception as e:  # noqa: BLE001 - metadata is a nicety; keep streaming
                        log.debug("Icecast metadata: %s", e)
                        self.title = t                     # don't retry every 2 s
            if time.time() - last_listeners > 30:
                last_listeners = time.time()
                try:
                    with urllib.request.urlopen(f"{self._server()}/status-json.xsl", timeout=5) as r:
                        src = json.loads(r.read().decode("utf-8", "replace")).get("icestats", {}).get("source")
                    for s in src if isinstance(src, list) else [src] if src else []:
                        if str(s.get("listenurl", "")).endswith(self.cfg["mount"]):
                            self.listeners = s.get("listeners")
                except Exception:  # noqa: BLE001 - not every server publishes this
                    pass

    # ------------------------------------------------------------ lifecycle
    def start(self):
        for target, name in ((self._run, "icecast"), (self._side, "icecast-meta")):
            t = threading.Thread(target=target, daemon=True, name=name)
            t.start()
            self._threads.append(t)

    def close(self):
        self.stop.set()
        with self.cv:
            self.cv.notify_all()
        p = self.proc
        if p:
            try:
                p.stdin.close()
            except OSError:
                pass
        for t in self._threads:
            t.join(4)

    def status(self) -> dict:
        c = self.cfg
        return {"on": True, "url": self.where, "format": c.get("format"), "bitrate": int(c.get("bitrate") or 128),
                "connected": bool(self.connected_at), "since": self.connected_at, "error": self.error,
                "reconnects": self.reconnects, "sent_min": round(self.total_sent / 8 / SR / 60, 1),
                "dropped_s": round(self.dropped / SR, 1), "listeners": self.listeners, "title": self.title,
                "processing": dict(self.processor.meter) if self.processor else None}
