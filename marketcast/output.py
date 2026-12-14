"""Per-market outputs: HLS and/or a push to an Icecast server.

Every output is an ffmpeg process fed raw PCM through a queue by its own
writer thread, so one wedged encoder (or an unreachable Icecast server) can
never stall the real-time mix loop or the other markets.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64encode
from collections import deque
from datetime import datetime, timezone

from .audio import CH, FFMPEG, SR

log = logging.getLogger(__name__)


def build_hls_cmd(cfg: dict, out_dir: str) -> list[str]:
    """Build the ffmpeg command line. `cfg` is the `hls:` config section."""
    if cfg.get("ffmpeg_args"):
        # Full override, for when the receiving device needs something exotic.
        repl = {"{dir}": out_dir, "{sr}": str(SR), "{ch}": str(CH)}
        args = []
        for a in cfg["ffmpeg_args"]:
            for k, v in repl.items():
                a = str(a).replace(k, v)
            args.append(a)
        return [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "warning",
                "-f", "s16le", "-ar", str(SR), "-ac", str(CH), "-i", "pipe:0"] + args

    seg_type = cfg.get("segment_type", "mpegts")
    ext = "m4s" if seg_type == "fmp4" else cfg.get("segment_ext", "ts")
    cmd = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "warning",
           "-f", "s16le", "-ar", str(SR), "-ac", str(CH), "-i", "pipe:0",
           "-c:a", cfg.get("codec", "aac"),
           "-b:a", str(cfg.get("bitrate", "128k")),
           "-ar", str(cfg.get("sample_rate", 48000)),
           "-ac", str(cfg.get("channels", 2))]
    if cfg.get("codec_args"):
        cmd += [str(a) for a in cfg["codec_args"]]
    flags = cfg.get("flags", ["delete_segments", "independent_segments", "omit_endlist",
                              "temp_file", "program_date_time", "discont_start"])
    cmd += ["-f", "hls",
            "-hls_time", str(cfg.get("segment_s", 6)),
            "-hls_list_size", str(cfg.get("list_size", 6)),
            "-hls_delete_threshold", str(cfg.get("delete_threshold", 3)),
            "-hls_segment_type", seg_type,
            "-hls_start_number_source", "epoch",
            "-hls_segment_filename", os.path.join(out_dir, f"seg_%d.{ext}")]
    if flags:
        cmd += ["-hls_flags", "+".join(flags)]
    if seg_type == "fmp4":
        cmd += ["-hls_fmp4_init_filename", "init.mp4"]
    if cfg.get("extra_args"):
        cmd += [str(a) for a in cfg["extra_args"]]
    cmd.append(os.path.join(out_dir, cfg.get("playlist", "index.m3u8")))
    return cmd


class HlsOutput:
    def __init__(self, market_id: str, root: str, cfg: dict, queue_s: float = 3.0, block_frames: int = 2400):
        self.market_id = market_id
        self.dir = os.path.join(root, market_id)
        self.cfg = cfg
        maxblocks = max(4, int(queue_s * SR / block_frames))
        self.q: "queue.Queue[bytes | None]" = queue.Queue(maxsize=maxblocks)
        self.proc: subprocess.Popen | None = None
        self.restarts = -1
        self.dropped = 0
        self.stderr_tail: deque[str] = deque(maxlen=10)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"hls-{market_id}")

    def start(self) -> None:
        self._thread.start()

    def write(self, pcm: bytes) -> None:
        try:
            self.q.put_nowait(pcm)
        except queue.Full:
            # Encoder is behind or restarting: drop the oldest block, keep real time.
            try:
                self.q.get_nowait()
            except queue.Empty:
                pass
            self.dropped += 1
            try:
                self.q.put_nowait(pcm)
            except queue.Full:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self.q.put_nowait(None)
        except queue.Full:
            pass
        if self._thread.ident is not None:  # never started: nothing to wait for
            self._thread.join(timeout=5)

    def _spawn(self) -> subprocess.Popen:
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir, exist_ok=True)
        cmd = build_hls_cmd(self.cfg, self.dir)
        self.restarts += 1
        log.info("[%s] starting encoder: %s", self.market_id, " ".join(cmd))
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=self._drain_stderr, args=(proc,), daemon=True).start()
        return proc

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        for line in iter(proc.stderr.readline, b""):
            text = line.decode(errors="replace").rstrip()
            if text:
                self.stderr_tail.append(text)
                log.warning("[%s] ffmpeg: %s", self.market_id, text)

    def _retry_delay(self) -> float:
        return 1.0

    def _run(self) -> None:
        while not self._stop.is_set():
            self._spawned_at = time.time()
            self.proc = self._spawn()
            try:
                while True:
                    data = self.q.get()
                    if data is None:
                        break
                    self.proc.stdin.write(data)
            except (BrokenPipeError, OSError) as e:
                log.error("[%s] encoder died (%s); restarting", self.market_id, e)
            finally:
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            if not self._stop.is_set():
                self._stop.wait(self._retry_delay())

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def status(self) -> dict:
        return {"alive": self.alive, "restarts": max(self.restarts, 0), "dropped_blocks": self.dropped,
                "queued_blocks": self.q.qsize(), "last_stderr": list(self.stderr_tail)[-3:]}


def _pdt(t: float) -> str:
    dt = datetime.fromtimestamp(t, timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


class PackedAacHlsOutput(HlsOutput):
    """HLS with packed-audio ADTS .aac segments, written by our own packager.

    Matches the Audacy-style layout the 5950s already consume:
      index.m3u8                      VERSION 6, TARGETDURATION 6, 15-segment window,
                                      INDEPENDENT-SEGMENTS, EXT-X-START, PROGRAM-DATE-TIME
                                      on every segment, JSON now-playing in each EXTINF title
      segments/segment-<seq>.aac      raw ADTS AAC-LC, cut on frame boundaries
    ffmpeg only encodes PCM -> ADTS; segmenting and the playlist are done here, so
    the media sequence keeps counting (and a DISCONTINUITY is marked) across encoder restarts.
    """

    def __init__(self, market_id: str, root: str, cfg: dict, meta_provider=None, **kw):
        super().__init__(market_id, root, cfg, **kw)
        self.meta_provider = meta_provider
        self.seg_s = float(cfg.get("segment_s", 6))
        self.target = int(cfg.get("target_duration", round(self.seg_s)))
        self.list_size = int(cfg.get("list_size", 15))
        self.keep_extra = int(cfg.get("keep_extra", 5))
        self.seg_dir = cfg.get("segment_dir", "segments")
        self.prefix = cfg.get("segment_prefix", "segment-")
        self.playlist = cfg.get("playlist", "index.m3u8")
        self.start_offset = cfg.get("start_offset", 0)  # EXT-X-START TIME-OFFSET; null to omit
        self.entries: deque = deque()
        self.retired: deque = deque()
        self.disc_seq = 0
        self.next_seq = 0
        self.segments_written = 0
        self._spawned_once = False
        self._pkg_lock = threading.Lock()

    def _cmd(self) -> list[str]:
        c = self.cfg
        cmd = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "warning",
               "-f", "s16le", "-ar", str(SR), "-ac", str(CH), "-i", "pipe:0",
               "-c:a", c.get("codec", "aac"), "-b:a", str(c.get("bitrate", "128k")),
               "-ar", str(c.get("sample_rate", 48000)), "-ac", str(c.get("channels", 2))]
        cmd += [str(a) for a in c.get("codec_args", [])]
        return cmd + ["-f", "adts", "pipe:1"]

    def _spawn(self) -> subprocess.Popen:
        if not self._spawned_once:
            shutil.rmtree(self.dir, ignore_errors=True)
            os.makedirs(os.path.join(self.dir, self.seg_dir), exist_ok=True)
        restart = self._spawned_once
        self._spawned_once = True
        self.restarts += 1
        cmd = self._cmd()
        log.info("[%s] starting encoder: %s", self.market_id, " ".join(cmd))
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=self._drain_stderr, args=(proc,), daemon=True).start()
        # Wall-clock time of the first sample this encoder will see (queued audio is older).
        anchor = time.time() - self.q.qsize() * (self._block_s or 0.05)
        with self._pkg_lock:
            self.next_seq = max(self.next_seq, int(anchor // self.seg_s))
        threading.Thread(target=self._package, args=(proc, anchor, restart), daemon=True,
                         name=f"pkg-{self.market_id}").start()
        return proc

    _block_s = None

    def _package(self, proc: subprocess.Popen, anchor: float, discontinuity: bool) -> None:
        seg_target = int(round(self.seg_s * SR))
        buf = b""
        seg = bytearray()
        total = 0          # samples packaged by this encoder instance
        seg_start = 0
        k = 1              # index of the next segment boundary
        meta = self._meta()
        disc = discontinuity
        while True:
            data = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(65536)
            if not data:
                break
            buf += data
            i, n = 0, len(buf)
            while n - i >= 7:
                if buf[i] != 0xFF or (buf[i + 1] & 0xF6) != 0xF0:  # lost ADTS sync
                    j = buf.find(b"\xff", i + 1)
                    i = n if j < 0 else j
                    continue
                flen = ((buf[i + 3] & 0x03) << 11) | (buf[i + 4] << 3) | (buf[i + 5] >> 5)
                if flen < 7:
                    i += 1
                    continue
                if n - i < flen:
                    break
                seg += buf[i:i + flen]
                total += 1024 * ((buf[i + 6] & 0x03) + 1)
                i += flen
                # Cut on the frame nearest each 6 s boundary so the average stays exact.
                if total >= k * seg_target - 512:
                    self._publish(bytes(seg), (total - seg_start) / SR, anchor + seg_start / SR, meta, disc)
                    disc = False
                    seg = bytearray()
                    seg_start = total
                    k += 1
                    meta = self._meta()
            buf = buf[i:]

    def _meta(self) -> str:
        try:
            m = self.meta_provider() if self.meta_provider else None
        except Exception:  # noqa: BLE001 - metadata must never break audio
            m = None
        return json.dumps(m, separators=(",", ":"), ensure_ascii=False) if m else ""

    def _publish(self, data: bytes, dur: float, pdt: float, meta: str, disc: bool) -> None:
        with self._pkg_lock:
            seq = self.next_seq
            self.next_seq += 1
            name = f"{self.seg_dir}/{self.prefix}{seq}.aac"
            path = os.path.join(self.dir, *name.split("/"))
            try:
                with open(path + ".tmp", "wb") as f:
                    f.write(data)
                os.replace(path + ".tmp", path)
                self.entries.append((seq, dur, pdt, meta, disc, name))
                while len(self.entries) > self.list_size:
                    old = self.entries.popleft()
                    if old[4]:
                        self.disc_seq += 1
                    self.retired.append(old[5])
                while len(self.retired) > self.keep_extra:
                    try:
                        os.remove(os.path.join(self.dir, *self.retired.popleft().split("/")))
                    except OSError:
                        pass
                self._write_playlist()
                self.segments_written += 1
            except OSError as e:
                log.error("[%s] segment write failed: %s", self.market_id, e)

    def _write_playlist(self) -> None:
        lines = ["#EXTM3U", "#EXT-X-VERSION:6", f"#EXT-X-TARGETDURATION:{self.target}",
                 f"#EXT-X-MEDIA-SEQUENCE:{self.entries[0][0]}"]
        if self.disc_seq:
            lines.append(f"#EXT-X-DISCONTINUITY-SEQUENCE:{self.disc_seq}")
        lines.append("#EXT-X-INDEPENDENT-SEGMENTS")
        if self.start_offset is not None:
            lines.append(f"#EXT-X-START:TIME-OFFSET={self.start_offset},PRECISE=YES")
        for seq, dur, pdt, meta, disc, name in self.entries:
            if disc:
                lines.append("#EXT-X-DISCONTINUITY")
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{_pdt(pdt)}")
            lines.append(f"#EXTINF:{dur:.3f},{meta}")
            lines.append(name)
        path = os.path.join(self.dir, self.playlist)
        with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(path + ".tmp", path)

    def status(self) -> dict:
        st = super().status()
        st.update(segments_written=self.segments_written, media_sequence=self.next_seq - 1)
        return st


_CRED = re.compile(r"(//[^:/@]+:)[^@]*@")


def redact(text: str) -> str:
    return _CRED.sub(r"\1***@", text)


def normalize_icecast_server(ice: dict) -> dict:
    """Accept what people paste into "server": a bare host, host:port, or a URL such as
    https://stream.example.com:8443/kabc. Returns a copy with host, port and tls split out
    (a port in the URL wins; https turns TLS on). A path is ignored: the mount is its own
    setting. Raises ValueError if the host can't be made sense of."""
    ice = dict(ice)
    raw = str(ice.get("host") or "").strip()
    if not raw:
        return ice
    if "://" in raw:
        u = urllib.parse.urlsplit(raw)
        if u.scheme.lower() not in ("http", "https"):
            raise ValueError(f"server {raw!r}: use a host name or an http(s):// address")
        if u.username or u.password:
            raise ValueError(f"server {raw!r}: put the user and password in their own fields")
        try:
            port = u.port
        except ValueError:
            raise ValueError(f"server {raw!r}: bad port") from None
        host = u.hostname or ""
        if u.scheme.lower() == "https":
            ice["tls"] = True
            if not port and int(ice.get("port") or 8000) == 8000:
                port = 443
        if port:
            ice["port"] = port
    else:
        host = raw.rstrip("/")
        m = re.fullmatch(r"([^:/\s\[\]]+):(\d{1,5})", host)
        if m:
            host, ice["port"] = m.group(1), int(m.group(2))
        if "/" in host:
            raise ValueError(f"server {raw!r}: just the host name here; the path goes in Mount")
    if not host or re.search(r"[\s/@]", host):
        raise ValueError(f"server {raw!r} is not a host name or IP address")
    ice["host"] = host
    return ice


class IcecastOutput(HlsOutput):
    """Push one market to an Icecast mount.

    ffmpeg only encodes (PCM in, MP3/AAC/Ogg out on stdout); marketcast itself is the
    source client, so it knows whether it is really connected and why not, and can
    reconnect with backoff without restarting the encoder. Speaks Icecast 2.4+
    (`PUT` + `Expect: 100-continue`) or, with legacy: true, older servers (`SOURCE`).
    Now-playing text goes through the server's /admin/metadata endpoint (MP3/AAC).
    """

    FORMATS = {  # format: (codec, container, content type)
        "mp3": ("libmp3lame", "mp3", "audio/mpeg"),
        "aac": ("aac", "adts", "audio/aac"),
        "opus": ("libopus", "ogg", "audio/ogg"),
        "ogg": ("libvorbis", "ogg", "audio/ogg"),
    }

    def __init__(self, market_id: str, cfg: dict, meta_provider=None, block_frames: int = 2400):
        super().__init__(market_id, "", cfg, block_frames=block_frames)
        self._thread.name = f"ice-{market_id}"
        self.meta_provider = meta_provider
        self.fmt = str(cfg.get("format") or "mp3").lower()
        self.sock = None
        self._sock_lock = threading.Lock()
        self.connected_since: float | None = None
        self.last_error: str | None = None
        self.connects = 0
        self.bytes_sent = 0
        self.meta_text = None
        self.meta_updates = 0
        self.meta_error = None
        self._wake = threading.Event()
        self._conn_thread = threading.Thread(target=self._connect_loop, daemon=True, name=f"ice-conn-{market_id}")
        self._meta_thread = threading.Thread(target=self._meta_loop, daemon=True, name=f"ice-meta-{market_id}")

    # ------------------------------------------------------------ addresses
    @property
    def mount(self) -> str:
        m = str(self.cfg.get("mount") or f"/{self.market_id}")
        return m if m.startswith("/") else "/" + m

    def _http_base(self) -> str:
        c = self.cfg
        return f"{'https' if c.get('tls') else 'http'}://{c['host']}:{int(c.get('port') or 8000)}"

    def public_url(self) -> str:
        return self._http_base() + self.mount

    def _auth(self, user: str | None = None, pw: str | None = None) -> str:
        user = user or str(self.cfg.get("user") or "source")
        pw = pw if pw is not None else str(self.cfg.get("password") or "")
        return "Basic " + b64encode(f"{user}:{pw}".encode()).decode()

    # ------------------------------------------------------------ encoder
    def _cmd(self) -> list[str]:
        c = self.cfg
        codec, container, _ = self.FORMATS[self.fmt]
        cmd = [FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
               "-f", "s16le", "-ar", str(SR), "-ac", str(CH), "-i", "pipe:0",
               "-c:a", codec, "-b:a", str(c.get("bitrate") or "128k"),
               "-ar", str(int(c.get("sample_rate") or (48000 if self.fmt == "opus" else 44100))),
               "-ac", str(int(c.get("channels") or 2)), "-flush_packets", "1"]
        if container == "mp3":
            cmd += ["-write_xing", "0", "-id3v2_version", "0"]
        return cmd + ["-f", container, "pipe:1"]

    def start(self) -> None:
        super().start()
        self._conn_thread.start()
        if self.cfg.get("metadata", True) and self.fmt in ("mp3", "aac"):
            self._meta_thread.start()

    def _spawn(self) -> subprocess.Popen:
        cmd = self._cmd()
        self.restarts += 1
        log.info("[%s] Icecast encoder: %s -> %s", self.market_id, " ".join(cmd[1:]), self.public_url())
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=self._drain_stderr, args=(proc,), daemon=True).start()
        threading.Thread(target=self._pump, args=(proc,), daemon=True, name=f"ice-pump-{self.market_id}").start()
        return proc

    def _pump(self, proc: subprocess.Popen) -> None:
        """Encoded audio -> the server. Discarded while disconnected (live radio: never catch up)."""
        fd = proc.stdout.fileno()
        while True:
            try:
                chunk = os.read(fd, 16384)
            except OSError:
                break
            if not chunk:
                break
            sock = self.sock
            if sock is None:
                continue
            try:
                sock.sendall(chunk)
                self.bytes_sent += len(chunk)
            except OSError as e:
                self._drop(f"connection lost: {e}")

    # ------------------------------------------------------------ connection
    def _connect_loop(self) -> None:
        fails = 0
        while not self._stop.is_set():
            if self.sock is not None:
                self._wake.wait(1.0)
                self._wake.clear()
                continue
            try:
                self._connect()
                fails = 0
                continue
            except (OSError, ValueError) as e:
                msg = str(e) or e.__class__.__name__
                if msg != self.last_error:
                    log.warning("[%s] Icecast %s: %s", self.market_id, self.public_url(), msg)
                self.last_error = msg
            fails += 1
            self._stop.wait(min(30.0, 2.0 ** min(fails, 5)))  # 2, 4, 8, 16, 30 s

    def _connect(self) -> None:
        c = self.cfg
        host, port = str(c["host"]), int(c.get("port") or 8000)
        s = socket.create_connection((host, port), timeout=10)
        try:
            if c.get("tls"):
                s = ssl.create_default_context().wrap_socket(s, server_hostname=host)
            _, _, ctype = self.FORMATS[self.fmt]
            br = re.sub(r"\D", "", str(c.get("bitrate") or "128"))
            hdr = {"Host": f"{host}:{port}", "Authorization": self._auth(), "User-Agent": "marketcast",
                   "Content-Type": ctype, "Ice-Name": str(c.get("name") or self.market_id),
                   "Ice-Public": "1" if c.get("public") else "0", "Ice-Audio-Info": f"bitrate={br}"}
            for key in ("description", "genre", "url"):
                if c.get(key):
                    hdr[f"Ice-{key.capitalize()}"] = str(c[key])
            if c.get("legacy"):
                head = f"SOURCE {self.mount} HTTP/1.0\r\n"
            else:
                head = f"PUT {self.mount} HTTP/1.1\r\n"
                hdr["Expect"] = "100-continue"
            s.sendall((head + "".join(f"{k}: {v}\r\n" for k, v in hdr.items()) + "\r\n").encode("utf-8"))
            line = b""
            while not line.endswith(b"\n") and len(line) < 1024:
                b = s.recv(1)
                if not b:
                    raise ConnectionError("server closed the connection")
                line += b
            parts = line.decode("latin-1").split(" ", 2)
            code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            if code not in (100, 200):
                reason = {401: "wrong source password (401)", 403: "refused (403): mount in use or not allowed",
                          404: "mount not found (404)", 405: "server doesn't accept PUT (405): set legacy: true"}
                raise ConnectionError(reason.get(code, f"server said: {line.decode('latin-1').strip()}"))
            # Skip the rest of the response header.
            buf = b""
            while not buf.endswith(b"\r\n\r\n") and not buf.endswith(b"\n\n") and len(buf) < 8192:
                b = s.recv(1)
                if not b:
                    break
                buf += b
                if buf in (b"\r\n", b"\n"):
                    break
            s.settimeout(10)
        except BaseException:
            s.close()
            raise
        with self._sock_lock:
            self.sock = s
        self.connected_since = time.time()
        self.connects += 1
        self.last_error = None
        self.meta_text = None  # resend now-playing on every new connection
        log.info("[%s] Icecast connected: %s", self.market_id, self.public_url())

    def _drop(self, why: str) -> None:
        with self._sock_lock:
            s, self.sock = self.sock, None
        if s is None:
            return
        try:
            s.close()
        except OSError:
            pass
        self.connected_since = None
        self.last_error = why
        log.warning("[%s] Icecast %s: %s; reconnecting", self.market_id, self.public_url(), why)
        self._wake.set()

    def close(self) -> None:
        super().close()
        self._drop("closed")

    # ------------------------------------------------------------ now playing
    @staticmethod
    def song_text(meta: dict | None) -> str | None:
        cur = (meta or {}).get("current") or {}
        artist, title = (cur.get("artist") or "").strip(), (cur.get("title") or "").strip()
        if artist and title and artist != title:
            return f"{artist} - {title}"
        return title or artist or None

    def _meta_loop(self) -> None:
        while not self._stop.wait(2.0):
            if not self.connected:
                continue
            try:
                text = self.song_text(self.meta_provider() if self.meta_provider else None)
            except Exception:  # noqa: BLE001 - metadata must never break audio
                continue
            if not text or text == self.meta_text:
                continue
            q = urllib.parse.urlencode({"mount": self.mount, "mode": "updinfo", "song": text, "charset": "UTF-8"})
            req = urllib.request.Request(self._http_base() + "/admin/metadata?" + q)
            req.add_header("Authorization", self._auth(self.cfg.get("admin_user"), self.cfg.get("admin_password")))
            req.add_header("User-Agent", "marketcast")
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    r.read()
                self.meta_error = None
                self.meta_updates += 1
            except (urllib.error.URLError, OSError) as e:
                if str(e) != self.meta_error:
                    log.warning("[%s] Icecast metadata update failed: %s", self.market_id, e)
                self.meta_error = str(e)
            self.meta_text = text  # don't hammer the server; retry on the next change

    # ------------------------------------------------------------ state
    @property
    def connected(self) -> bool:
        return self.sock is not None

    @property
    def alive(self) -> bool:
        return HlsOutput.alive.fget(self) and self.connected

    def status(self) -> dict:
        st = super().status()
        st.update(alive=self.alive, encoder_running=HlsOutput.alive.fget(self), connected=self.connected,
                  connected_s=int(time.time() - self.connected_since) if self.connected_since else 0,
                  error=self.last_error, connects=self.connects, bytes_sent=self.bytes_sent,
                  mount=self.public_url(), format=self.fmt, bitrate=self.cfg.get("bitrate") or "128k",
                  metadata=self.meta_text, metadata_updates=self.meta_updates, metadata_error=self.meta_error)
        return st


class MarketOutputs:
    """Everything one market's audio goes to: HLS, an Icecast mount, or both.
    `spec` = {"hls": bool, "icecast": dict | None}. reconfigure() swaps outputs live."""

    def __init__(self, market_id: str, root: str, hls_cfg: dict, block_frames: int, meta_provider, spec: dict):
        self.market_id, self.root, self.hls_cfg = market_id, root, hls_cfg
        self.block_frames, self.meta_provider = block_frames, meta_provider
        self.spec = {"hls": False, "icecast": None}
        self.hls = None
        self.ice = None
        self.started = False
        self._apply(spec)

    def _make_hls(self):
        return make_output(self.market_id, self.root, self.hls_cfg, self.block_frames, self.meta_provider)

    def _apply(self, spec: dict) -> list:
        old = []
        if bool(spec.get("hls")) != bool(self.spec.get("hls")):
            if self.hls:
                old.append(self.hls)
            self.hls = self._make_hls() if spec.get("hls") else None
            if self.hls and self.started:
                self.hls.start()
        if spec.get("icecast") != self.spec.get("icecast"):
            if self.ice:
                old.append(self.ice)
            self.ice = (IcecastOutput(self.market_id, spec["icecast"], self.meta_provider, self.block_frames)
                        if spec.get("icecast") else None)
            if self.ice and self.started:
                self.ice.start()
        self.spec = {"hls": bool(spec.get("hls")), "icecast": spec.get("icecast")}
        return old

    def reconfigure(self, spec: dict) -> bool:
        """Called from the mix loop between blocks: must not block."""
        old = self._apply(spec)
        for o in old:
            threading.Thread(target=o.close, daemon=True, name=f"close-{self.market_id}").start()
        if old or any(spec.get(k) and not self.spec.get(k) for k in spec):
            log.info("[%s] outputs now: %s", self.market_id, ", ".join(self.kinds) or "none")
        return bool(old)

    @property
    def kinds(self) -> list[str]:
        return [k for k, o in (("hls", self.hls), ("icecast", self.ice)) if o]

    def start(self) -> None:
        self.started = True
        for o in (self.hls, self.ice):
            if o:
                o.start()

    def write(self, pcm: bytes) -> None:
        for o in (self.hls, self.ice):
            if o:
                o.write(pcm)

    def close(self) -> None:
        for o in (self.hls, self.ice):
            if o:
                o.close()

    def down(self) -> list[str]:
        return [k for k, o in (("hls", self.hls), ("icecast", self.ice)) if o and not o.alive]

    @property
    def alive(self) -> bool:
        return not self.down()

    def status(self) -> dict:
        st = self.hls.status() if self.hls else {}
        st.update(alive=self.alive, outputs=self.kinds, hls=bool(self.hls),
                  hls_alive=self.hls.alive if self.hls else None,
                  icecast=self.ice.status() if self.ice else None)
        return st


def make_output(market_id: str, root: str, cfg: dict, block_frames: int, meta_provider=None) -> HlsOutput:
    if cfg.get("mode", "packed_aac") == "packed_aac":
        out = PackedAacHlsOutput(market_id, root, cfg, meta_provider=meta_provider, block_frames=block_frames)
        out._block_s = block_frames / SR
        return out
    return HlsOutput(market_id, root, cfg, block_frames=block_frames)
