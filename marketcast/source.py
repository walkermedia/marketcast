"""Network feed ingest.

The feed is decoded ONCE to PCM and placed in a jitter buffer that every
market reads from. Cues parsed from metadata are stamped with the sample
position they belong to, so they fire in sync with the audio they were
embedded in (not when the metadata block happened to arrive).
"""
from __future__ import annotations

import base64
import heapq
import itertools
import collections
import logging
import re
import socket
import sys
import ssl
import subprocess
import threading
import time
import urllib.parse
from collections import deque

import numpy as np

from .audio import CH, FFMPEG, SR
from .triggers import Cue, TriggerParser, cue_summary, decode_icy, parse_icy_metadata

log = logging.getLogger(__name__)


class PcmBuffer:
    """Jitter buffer between the (bursty) network and the (steady) engine clock."""

    def __init__(self, prebuffer_s: float, max_s: float):
        self.prebuffer = int(prebuffer_s * SR)
        self.max = max(int(max_s * SR), self.prebuffer * 2)
        self._chunks: deque[np.ndarray] = deque()
        self._avail = 0
        self.read_pos = 0
        self.write_pos = 0
        self._events: list = []
        self._seq = itertools.count()
        self._lock = threading.Lock()
        self.running = False
        self.underruns = 0
        self.drops = 0
        # Soft clock-drift correction: keep latency within +/- slack of the target
        # by reading 1-4 samples more/less per block and resampling (<=0.17% speed change).
        self.slack = max(int(self.prebuffer * 0.25), SR // 20)
        self.corrections = 0

    def push(self, arr: np.ndarray) -> None:
        with self._lock:
            self._chunks.append(arr)
            self._avail += len(arr)
            self.write_pos += len(arr)

    def add_event(self, pos: int, cue: Cue) -> None:
        with self._lock:
            heapq.heappush(self._events, (pos, next(self._seq), cue))

    def read(self, n: int):
        """Return (pcm[n,2] or None on underrun, absolute start position, source frames consumed)."""
        with self._lock:
            if not self.running:
                if self._avail < self.prebuffer:
                    return None, self.read_pos, 0
                self.running = True
                log.info("network buffer primed (%.1fs)", self._avail / SR)
            if self._avail < n + 4:
                self.running = False
                self.underruns += 1
                log.warning("network buffer underrun; re-priming")
                return None, self.read_pos, 0
            if self._avail > self.max:
                # Sender clock is faster than ours (or a burst arrived): skip ahead.
                self._consume(self._avail - self.prebuffer)
                self.drops += 1
                log.warning("network buffer overflow; skipped ahead to %.1fs latency", self.prebuffer / SR)
            take = n
            err = self._avail - self.prebuffer
            if abs(err) > self.slack:  # 1..4 samples per block: absorbs up to ~1600 ppm
                k = min(4, 1 + (abs(err) - self.slack) // self.slack)
                take = n + k if err > 0 else n - k
            start = self.read_pos
            data = self._consume(take)
            if take != n:
                self.corrections += 1
                x = np.linspace(0, take - 1, n)
                idx = np.arange(take)
                data = np.stack([np.interp(x, idx, data[:, c]) for c in range(CH)], axis=1).astype(np.float32)
            return data, start, take

    def _consume(self, n: int) -> np.ndarray:
        out = np.empty((n, CH), np.float32)
        got = 0
        while got < n:
            c = self._chunks[0]
            take = min(len(c), n - got)
            out[got:got + take] = c[:take]
            if take == len(c):
                self._chunks.popleft()
            else:
                self._chunks[0] = c[take:]
            got += take
        self._avail -= n
        self.read_pos += n
        return out

    def pop_events(self, upto: int) -> list[tuple[int, Cue]]:
        out = []
        with self._lock:
            while self._events and self._events[0][0] < upto:
                pos, _, cue = heapq.heappop(self._events)
                out.append((pos, cue))
        return out

    def status(self) -> dict:
        with self._lock:
            return {
                "running": self.running,
                "buffered_s": round(self._avail / SR, 2),
                "underruns": self.underruns,
                "overflows": self.drops,
                "drift_corrections": self.corrections,
                "pending_cues": len(self._events),
            }


class _DecoderReader(threading.Thread):
    """Pumps ffmpeg's f32le stdout into the PcmBuffer."""

    def __init__(self, proc: subprocess.Popen, buf: PcmBuffer):
        super().__init__(daemon=True, name="decoder-reader")
        self.proc = proc
        self.buf = buf
        self.frames = 0

    def run(self) -> None:
        frame_bytes = 4 * CH
        leftover = b""
        while True:
            data = self.proc.stdout.read1(65536) if hasattr(self.proc.stdout, "read1") else self.proc.stdout.read(65536)
            if not data:
                return
            data = leftover + data
            usable = len(data) - len(data) % frame_bytes
            leftover = data[usable:]
            if usable:
                arr = np.frombuffer(data[:usable], dtype="<f4").reshape(-1, CH).copy()
                self.buf.push(arr)
                self.frames += len(arr)


_HOST_RX = re.compile(r"^[A-Za-z0-9.\-]+(:\d+)?(?=[/?#]|$)|^\[[0-9A-Fa-f:.]+\](:\d+)?(?=[/?#]|$)")


def split_credentials(url: str) -> tuple[str, str | None, str | None]:
    """Take user:password out of a stream URL -> (url without them, user, password).

    Tolerates passwords typed without %-encoding, even ones containing @ # / ? or :,
    by taking the userinfo up to the last @ that is followed by a plain host name.
    A path that merely contains @ (http://host/mount@x) is left alone: userinfo
    with a / ? or # in it must have the user:password colon before it."""
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url, None, None
    at = len(rest)
    while True:
        at = rest.rfind("@", 0, at)
        if at < 0:
            return url, None, None
        userinfo = rest[:at]
        cut = min((userinfo.find(c) for c in "/?#" if c in userinfo), default=-1)
        if _HOST_RX.match(rest[at + 1:]) and (cut < 0 or 0 <= userinfo.find(":") < cut):
            break
    host = rest[at + 1:]
    user, _, pw = userinfo.partition(":")
    return f"{scheme}://{host}", urllib.parse.unquote(user), urllib.parse.unquote(pw)


def redact_url(url: str | None) -> str | None:
    """The URL as it may be shown or logged: never with its password."""
    if not url:
        return url
    clean, user, _ = split_credentials(url)
    if user is None:
        return url
    scheme, _, rest = clean.partition("://")
    return f"{scheme}://{user}:***@{rest}"


class Source:
    def __init__(self, cfg: dict, parser: TriggerParser, buf: PcmBuffer, cue_offset_ms: float):
        self.cfg = cfg
        self.urls = self._targets(cfg)
        if not self.urls:
            raise ValueError("source has nothing to connect to (set source.urls, or channel/address for livewire)")
        self.parser = parser
        self.buf = buf
        self.cue_offset = int(cue_offset_ms * SR / 1000)
        self.stop = threading.Event()
        self.connected = False
        self.current_url = None
        self.connects = 0
        self.last_error = None
        self.last_fields: dict = {}
        self.last_cue: dict | None = None
        self.last_song: dict = {}
        self.last_song_at = 0.0
        # Icecast inspector: every metadata change from the feed, and what it did.
        self.meta_log: collections.deque = collections.deque(maxlen=300)
        self.meta_blocks = 0          # metadata blocks received (changed or not) since start
        self.stream_info: dict = {}   # icy-* headers of the current connection
        self._thread = threading.Thread(target=self._loop, daemon=True, name="source")

    def start(self) -> None:
        self._thread.start()

    def _loop(self) -> None:
        i = 0
        backoff = float(self.cfg.get("reconnect_s", 2))
        while not self.stop.is_set():
            url = self.urls[i % len(self.urls)]
            self.current_url = redact_url(url)
            try:
                self.connects += 1
                self._run_once(url)
                self.last_error = "stream ended"
            except Exception as e:  # noqa: BLE001 - keep reconnecting no matter what
                self.last_error = str(e) if isinstance(e, StreamError) else f"{type(e).__name__}: {e}"
                log.warning("source %s: %s", self.current_url, self.last_error)
            self.connected = False
            i += 1  # rotate to backup URL (if any)
            self.stop.wait(backoff)

    @staticmethod
    def _targets(cfg: dict) -> list[str]:
        return cfg.get("urls") or ([cfg["url"]] if cfg.get("url") else [])

    def _run_once(self, url: str) -> None:
        raise NotImplementedError

    def emit_now(self, cue: Cue) -> None:
        """For real-time cue sources (GPIO, relays): the cue belongs to the newest audio received."""
        self._emit(self.buf.write_pos, cue)

    def _emit(self, pos: int, cue: Cue) -> None:
        pos = max(pos + self.cue_offset, 0)
        self.buf.add_event(pos, cue)
        self.last_cue = {"action": cue.action, "raw": cue.raw, "at": time.time()}
        log.info("cue %s (%r) scheduled at +%.2fs", cue.action, cue.raw, (pos - self.buf.read_pos) / SR)

    def status(self) -> dict:
        return {
            "type": self.cfg.get("type"),
            "url": self.current_url,
            "connected": self.connected,
            "connects": self.connects,
            "last_error": self.last_error,
            "last_metadata": self.last_fields,
            "last_cue": self.last_cue,
            "buffer": self.buf.status(),
        }


def _decoder_cmd(input_fmt: str | None) -> list[str]:
    cmd = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error",
           "-probesize", "32768", "-analyzeduration", "0", "-fflags", "nobuffer"]
    if input_fmt:
        cmd += ["-f", input_fmt]
    return cmd + ["-i", "pipe:0", "-vn", "-f", "f32le", "-ac", str(CH), "-ar", str(SR), "pipe:1"]


_CTYPE_FMT = {
    "audio/mpeg": "mp3", "audio/mp3": "mp3",
    "audio/aac": "aac", "audio/aacp": "aac", "audio/x-aac": "aac",
    "application/ogg": "ogg", "audio/ogg": "ogg", "audio/flac": "flac",
}


class StreamError(ConnectionError):
    """A feed problem explained in plain words (shown on Status as is)."""


class IcecastSource(Source):
    """Icecast/Shoutcast HTTP stream with inline ICY metadata.

    Listener sign-in: source.username / source.password (sent to every URL in the
    list), or user:password@ in a URL (that URL's own, which wins)."""

    def _connect(self, url: str, redirects: int = 5, auth: tuple[str, str] | None = None):
        clean, user, pw = split_credentials(url)
        if user is not None:
            auth = (user, pw or "")
        elif auth is None and self.cfg.get("username"):
            auth = (str(self.cfg["username"]), str(self.cfg.get("password") or ""))
        u = urllib.parse.urlsplit(clean)
        if u.scheme not in ("http", "https", "icy"):
            raise StreamError(f"stream URL must start with http:// or https:// (got {redact_url(url)!r})")
        if not u.hostname:
            raise StreamError(f"can't find a server name in {redact_url(url)!r}")
        https = u.scheme == "https"
        try:
            port = u.port or (443 if https else 80)
        except ValueError:
            raise StreamError(f"bad port in {redact_url(url)!r}") from None
        timeout = float(self.cfg.get("timeout_s", 10))
        try:
            sock = socket.create_connection((u.hostname, port), timeout=timeout)
        except socket.gaierror:
            raise StreamError(f"can't look up the server name {u.hostname!r} (DNS): check the URL, "
                              "and that the container can reach the internet") from None
        except (TimeoutError, socket.timeout):
            raise StreamError(f"no answer from {u.hostname}:{port} within {timeout:g}s: wrong port, "
                              "a firewall, or the server is down") from None
        except ConnectionRefusedError:
            raise StreamError(f"{u.hostname}:{port} refused the connection: wrong port, or the server is down") from None
        if https:
            try:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname)
            except ssl.SSLError as e:
                sock.close()
                raise StreamError(f"secure connection (https) to {u.hostname} failed: {e.reason or e}. "
                                  "If the server doesn't do https, use http://") from None
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        default_port = 443 if https else 80
        host = u.hostname if port == default_port else f"{u.hostname}:{port}"
        if ":" in u.hostname:
            host = f"[{u.hostname}]" + ("" if port == default_port else f":{port}")
        lines = [f"GET {path} HTTP/1.0", f"Host: {host}", "User-Agent: marketcast/1.0",
                 "Icy-MetaData: 1", "Accept: */*", "Connection: close"]
        if auth:
            cred = f"{auth[0]}:{auth[1]}"
            lines.append("Authorization: Basic " + base64.b64encode(cred.encode("utf-8")).decode())
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        f = sock.makefile("rb")
        status = f.readline().decode("latin-1").strip()  # "HTTP/1.0 200 OK" or "ICY 200 OK"
        parts = status.split()
        code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        headers = {}
        while True:
            line = f.readline()
            if line in (b"\r\n", b"\n", b""):
                break
            k, _, v = line.decode("latin-1").partition(":")
            headers[k.strip().lower()] = v.strip()
        if code in (301, 302, 303, 307, 308) and "location" in headers and redirects > 0:
            sock.close()
            nxt = urllib.parse.urljoin(clean, headers["location"])
            same_host = urllib.parse.urlsplit(nxt).hostname == u.hostname
            log.info("stream %s redirects to %s", redact_url(url), redact_url(nxt))
            return self._connect(nxt, redirects - 1, auth if same_host else None)
        if code != 200:
            sock.close()
            where = redact_url(url)
            if code == 401:
                raise StreamError(
                    f"the server wants a username and password for {where} (401): set them in Input & cues"
                    if not auth else
                    f"the server refused the username/password for {where} (401): check them "
                    f"(sent user {auth[0]!r}, password of {len(auth[1])} characters)")
            if code == 403:
                raise StreamError(f"the server refused {where} (403 Forbidden): the account may not be allowed this "
                                  "mount, the mount may be full (max listeners), or this server's IP is blocked")
            if code == 404:
                raise StreamError(f"no such stream at {where} (404): check the mount name; it is case-sensitive")
            if not code:
                raise StreamError(f"{where} didn't answer like an Icecast/HTTP server (first line {status[:60]!r})")
            raise StreamError(f"{where} answered {status!r}")
        return sock, f, headers

    def _on_metadata(self, block: bytes, first_meta: bool) -> Cue | None:
        """One ICY metadata block: log it for the inspector; return the cue to fire, if any."""
        text = decode_icy(block)
        fields = parse_icy_metadata(block)
        self.meta_blocks += 1
        if fields and fields != self.last_fields:
            self.last_fields = fields
            log.debug("metadata: %s", fields)
            cue = self.parser.parse(fields)
            if not cue and fields != self.last_song:
                self.last_song, self.last_song_at = fields, time.time()
            entry = {"at": time.time(), "event": "metadata", "text": text, "fields": fields,
                     "cue": cue_summary(cue), "fired": False}
            self.meta_log.append(entry)
            if cue and (not first_meta or self.cfg.get("fire_initial_cue")):
                entry["fired"] = True
                return cue
            if cue:
                log.info("ignoring cue already in progress at connect: %r", cue.raw)
                entry["note"] = "already showing when marketcast connected: not fired"
        elif fields and self.meta_log and self.meta_log[-1].get("event") == "metadata":
            # Same metadata sent again: it doesn't cue again. Count it so the inspector
            # can show a repeated cue that was ignored.
            last = self.meta_log[-1]
            last["repeats"] = last.get("repeats", 0) + 1
            last["last_at"] = time.time()
        elif not fields and text:
            self.meta_log.append({"at": time.time(), "event": "unparsed", "text": text})
        return None

    def _run_once(self, url: str) -> None:
        sock, f, headers = self._connect(url)
        metaint = int(headers.get("icy-metaint", "0") or 0)
        ctype = headers.get("content-type", "").split(";")[0].strip().lower()
        fmt = self.cfg.get("format") or _CTYPE_FMT.get(ctype)
        try:
            br = int(headers.get("icy-br", "0").split(",")[0] or 0)
        except ValueError:
            br = 0
        log.info("connected to %s (type=%s metaint=%d br=%s)", redact_url(url), ctype or "?", metaint, br or "?")
        self.stream_info = {"url": redact_url(url), "connected_at": time.time(), "content_type": ctype, "metaint": metaint,
                            **{k[4:]: v for k, v in headers.items() if k.startswith("icy-") and k != "icy-metaint"}}
        self.meta_log.append({"at": time.time(), "event": "connected", "text": f"connected to {redact_url(url)}"})
        self.last_fields = {}  # so the title showing at connect is logged (it isn't fired: see first_meta)
        if not metaint:
            log.warning("server sent no icy-metaint: metadata cues will not work on this stream")
        dec = subprocess.Popen(_decoder_cmd(fmt), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        reader = _DecoderReader(dec, self.buf)
        reader.start()
        base = self.buf.write_pos  # first sample this connection will produce
        bytes_in = 0
        first_meta = True
        self.connected = True
        try:
            while not self.stop.is_set():
                if metaint:
                    audio = f.read(metaint)
                    if len(audio) < metaint:
                        raise EOFError("stream closed")
                    dec.stdin.write(audio)
                    bytes_in += len(audio)
                    lb = f.read(1)
                    if not lb:
                        raise EOFError("stream closed")
                    mlen = lb[0] * 16
                    if mlen:
                        block = f.read(mlen)
                        if len(block) < mlen:
                            raise EOFError("stream closed")
                        cue = self._on_metadata(block, first_meta)
                        if cue:
                            self._emit(self._position_of(base, bytes_in, br, reader), cue)
                        first_meta = False
                else:
                    data = f.read1(16384)
                    if not data:
                        raise EOFError("stream closed")
                    dec.stdin.write(data)
                    bytes_in += len(data)
        finally:
            try:
                sock.close()
            except OSError:
                pass
            try:
                dec.stdin.close()
            except OSError:
                pass
            try:
                dec.wait(timeout=3)
            except subprocess.TimeoutExpired:
                dec.kill()
            reader.join(timeout=3)

    @staticmethod
    def _position_of(base: int, bytes_in: int, br_kbps: int, reader: _DecoderReader) -> int:
        """Map 'compressed bytes received before this metadata' to a decoded sample position."""
        if br_kbps > 0:
            return base + int(bytes_in * SR / (br_kbps * 125.0))
        if reader.frames > SR * 10 and bytes_in:
            return base + int(bytes_in * (reader.frames / bytes_in))
        return base + reader.frames


class FfmpegSource(Source):
    """Anything ffmpeg can open (HLS, SRT, RTP, files...). No inline cues: use the HTTP cue API."""

    def _run_once(self, url: str) -> None:
        cmd = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error"]
        if self.cfg.get("realtime"):
            cmd += ["-re"]
        if self.cfg.get("loop"):
            cmd += ["-stream_loop", "-1"]
        cmd += ["-i", url, "-vn", "-f", "f32le", "-ac", str(CH), "-ar", str(SR), "pipe:1"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
        reader = _DecoderReader(proc, self.buf)
        reader.start()
        self.connected = True
        try:
            while not self.stop.is_set() and reader.is_alive():
                reader.join(timeout=0.5)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


_NETWORK_HINT = ("In Docker the container must share the server's network: set MARKETCAST_NETWORK_MODE=host "
                 "on the stack (and MARKETCAST_HTTP_PORT to the web port), then redeploy.")


def livewire_address(channel: int) -> str:
    """Livewire channel number -> standard-stream multicast group (239.192.hi.lo)."""
    channel = int(channel)
    if not 1 <= channel <= 32767:
        raise ValueError(f"livewire channel {channel} out of range 1-32767")
    return f"239.192.{channel >> 8}.{channel & 0xFF}"


class RtpSource(Source):
    """Livewire / Livewire+ / AES67 (RTP, L24 or L16, 48 kHz) received natively.

    Joins the multicast group, reorders nothing (LAN), and fills lost packets with
    silence using the RTP timestamp so timing never slips. No inline cues: pair it
    with GPIO (the satellite receiver's relays) or the HTTP cue API.
    """

    @staticmethod
    def _targets(cfg: dict) -> list[str]:
        port = int(cfg.get("port", 5004))
        out = []
        for ch in [cfg.get("channel")] + list(cfg.get("backup_channels") or []):
            if ch:
                out.append(f"{livewire_address(ch)}:{port}")
        for a in [cfg.get("address")] + list(cfg.get("backup_addresses") or []):
            if a:
                out.append(a if ":" in a else f"{a}:{port}")
        return out

    def _run_once(self, target: str) -> None:
        group, port = target.rsplit(":", 1)
        port = int(port)
        enc = str(self.cfg.get("encoding", "L24")).upper()
        width = {"L24": 3, "L16": 2}[enc]
        chans = int(self.cfg.get("channels", 2))
        if int(self.cfg.get("sample_rate", SR)) != SR:
            raise ValueError("only 48 kHz RTP streams are supported")
        iface = self.cfg.get("interface") or "0.0.0.0"
        frame_bytes = width * chans

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        multicast = 224 <= int(group.split(".")[0]) <= 239
        try:
            # Binding to the group (Linux) means only that group's packets reach this socket,
            # not every group on this port that anything on the server has joined.
            sock.bind((group, port))
        except OSError:
            sock.bind(("" if multicast or iface == "0.0.0.0" else iface, port))  # Windows can't bind to a group
        if multicast and sys.platform.startswith("linux"):
            try:  # and don't deliver groups other sockets joined (IP_MULTICAST_ALL defaults to on)
                sock.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_MULTICAST_ALL", 49), 0)
            except OSError:
                pass
        if multicast:
            mreq = socket.inet_aton(group) + socket.inet_aton(iface)
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            except OSError as e:
                sock.close()
                where = f"the interface {iface}" if iface != "0.0.0.0" else "the default interface"
                raise ConnectionError(
                    f"can't join Livewire group {group} on {where} ({e.strerror or e}). "
                    + (f"{iface} must be an IP address of this server on the Livewire network. "
                       if iface != "0.0.0.0" else "Set Host NIC IP to this server's address on the Livewire network. ")
                    + _NETWORK_HINT) from None
        timeout = float(self.cfg.get("timeout_s", 3))
        sock.settimeout(timeout)
        log.info("listening for %s RTP on %s:%d (interface %s)", enc, group, port, iface)

        self.packets = self.lost = self.late = self.other = 0
        self.stream = None  # (sender, SSRC) we locked onto: anything else on this port is ignored
        exp_seq = exp_ts = None
        pending: list[np.ndarray] = []
        pending_frames = 0
        flush_at = SR // 100  # hand audio to the buffer every ~10 ms
        buf = bytearray(9000)
        try:
            while not self.stop.is_set():
                try:
                    n, sender = sock.recvfrom_into(buf)
                except socket.timeout:
                    if not self.packets:
                        raise TimeoutError(
                            f"joined {group}:{port} via {iface if iface != '0.0.0.0' else 'the default interface'}, "
                            f"but no audio arrived in {timeout:g} s. Check: the channel number is the source's "
                            "Livewire channel; that source is on and streaming; Host NIC IP is this server's "
                            "address on the Livewire network; the switch has an IGMP querier. "
                            + _NETWORK_HINT) from None
                    raise TimeoutError(f"Livewire audio on {group}:{port} stopped: no packets for {timeout:g} s") from None
                if n < 12 or (buf[0] >> 6) != 2:
                    continue
                key = (sender[0], bytes(buf[8:12]))
                if self.stream is None:
                    self.stream = key
                    log.info("livewire: receiving from %s (SSRC %s)", sender[0], key[1].hex())
                elif key != self.stream:
                    self.other += 1  # a second stream on the same group/port (another sender, or
                    continue         # a Livestream and a standard stream): mixing them garbles audio
                cc = buf[0] & 0x0F
                hdr = 12 + 4 * cc
                if buf[0] & 0x10:  # header extension
                    if n < hdr + 4:
                        continue
                    hdr += 4 + 4 * int.from_bytes(buf[hdr + 2:hdr + 4], "big")
                end = n - (buf[n - 1] if buf[0] & 0x20 else 0)  # padding
                payload = bytes(buf[hdr:end])
                frames = len(payload) // frame_bytes
                if frames == 0:
                    continue
                seq = int.from_bytes(buf[2:4], "big")
                ts = int.from_bytes(buf[4:8], "big")
                if exp_seq is not None:
                    d = (seq - exp_seq) & 0xFFFF
                    if d >= 0x8000:  # older than expected: late duplicate/reorder, drop
                        self.late += 1
                        continue
                    if d:
                        gap = (ts - exp_ts) & 0xFFFFFFFF
                        if 0 < gap <= SR:
                            pending.append(np.zeros((gap, CH), np.float32))
                            pending_frames += gap
                        self.lost += d
                exp_seq = (seq + 1) & 0xFFFF
                exp_ts = (ts + frames) & 0xFFFFFFFF
                self.packets += 1
                self.connected = True

                raw = np.frombuffer(payload, np.uint8, frames * frame_bytes)
                if width == 3:
                    b = raw.reshape(-1, 3).astype(np.int32)
                    v = ((b[:, 0] << 24) | (b[:, 1] << 16) | (b[:, 2] << 8)) >> 8
                    pcm = v.astype(np.float32) * (1.0 / 8388608.0)
                else:
                    pcm = raw.view(">i2").astype(np.float32) * (1.0 / 32768.0)
                pcm = pcm.reshape(-1, chans)
                if chans == 1:
                    pcm = np.repeat(pcm, 2, axis=1)
                elif chans > 2:
                    pcm = pcm[:, :2]
                pending.append(pcm)
                pending_frames += len(pcm)
                if pending_frames >= flush_at:
                    self.buf.push(np.concatenate(pending) if len(pending) > 1 else pending[0])
                    pending, pending_frames = [], 0
        finally:
            sock.close()

    def status(self) -> dict:
        st = super().status()
        st.update(packets=getattr(self, "packets", 0), lost_packets=getattr(self, "lost", 0),
                  late_packets=getattr(self, "late", 0), other_stream_packets=getattr(self, "other", 0),
                  sender=(f"{self.stream[0]} SSRC {self.stream[1].hex()}" if getattr(self, "stream", None) else None))
        return st


def make_source(cfg: dict, parser: TriggerParser, buf: PcmBuffer, cue_offset_ms: float) -> Source:
    kind = cfg.get("type", "icecast")
    if kind == "icecast":
        return IcecastSource(cfg, parser, buf, cue_offset_ms)
    if kind == "ffmpeg":
        return FfmpegSource(cfg, parser, buf, cue_offset_ms)
    if kind in ("livewire", "aes67", "rtp"):
        return RtpSource(cfg, parser, buf, cue_offset_ms)
    raise ValueError(f"unknown source type {kind!r}")
