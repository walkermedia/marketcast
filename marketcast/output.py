"""Per-market HLS encoder: an ffmpeg process fed raw PCM through a queue.

Each market gets its own writer thread so one wedged encoder can never stall
the real-time mix loop or the other markets.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import subprocess
import threading
import time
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

    def _run(self) -> None:
        while not self._stop.is_set():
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
                time.sleep(1)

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


def make_output(market_id: str, root: str, cfg: dict, block_frames: int, meta_provider=None) -> HlsOutput:
    if cfg.get("mode", "packed_aac") == "packed_aac":
        out = PackedAacHlsOutput(market_id, root, cfg, meta_provider=meta_provider, block_frames=block_frames)
        out._block_s = block_frames / SR
        return out
    return HlsOutput(market_id, root, cfg, block_frames=block_frames)
