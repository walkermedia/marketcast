"""Audio primitives: constants, file decoding and a shared decoded-clip cache.

All mixing happens at a fixed internal format: 48 kHz, stereo, float32.
Decoded clips are stored as int16 to halve memory; they are converted to
float on the fly, one block at a time.
"""
from __future__ import annotations

import collections
import logging
import os
import queue
import subprocess
import threading

import numpy as np

log = logging.getLogger(__name__)

SR = 48000
CH = 2
FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")


def db_to_gain(db: float) -> float:
    return float(10 ** (float(db) / 20.0))


class Clip:
    __slots__ = ("path", "data")

    def __init__(self, path: str, data: np.ndarray):
        self.path = path
        self.data = data  # int16, shape (frames, 2)

    @property
    def frames(self) -> int:
        return self.data.shape[0]

    @property
    def seconds(self) -> float:
        return self.frames / SR

    def read(self, start: int, n: int) -> np.ndarray:
        return self.data[start:start + n].astype(np.float32) * (1.0 / 32768.0)


class _Failed:
    def __repr__(self):
        return "FAILED"


FAILED = _Failed()


def decode_file(path: str, normalize_lufs: float | None = None) -> np.ndarray:
    """Decode any ffmpeg-readable file to int16 stereo at SR."""
    cmd = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", path, "-vn"]
    if normalize_lufs is not None:
        cmd += ["-af", f"loudnorm=I={normalize_lufs}:TP=-1.0:LRA=11"]
    cmd += ["-f", "s16le", "-acodec", "pcm_s16le", "-ac", str(CH), "-ar", str(SR), "pipe:1"]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.decode(errors="replace").strip()[-400:] or "ffmpeg failed")
    data = np.frombuffer(res.stdout, dtype="<i2")
    data = data[: data.size - data.size % CH]
    if data.size == 0:
        raise RuntimeError("no audio decoded")
    return data.reshape(-1, CH)


class AudioCache:
    """Decodes files on background threads and keeps them in an LRU by byte budget.

    The real-time loop only ever calls get()/request(), which never block on I/O.
    """

    def __init__(self, budget_mb: int = 1024, workers: int = 2, normalize_lufs: float | None = None):
        self.budget = int(budget_mb) * 1024 * 1024
        self.normalize_lufs = normalize_lufs
        self._clips: "collections.OrderedDict[str, object]" = collections.OrderedDict()
        self._bytes = 0
        self._pending: set[str] = set()
        self._lock = threading.Lock()
        self._q: "queue.Queue[str]" = queue.Queue()
        self.loaded = 0
        self.failed = 0
        for i in range(max(1, int(workers))):
            threading.Thread(target=self._worker, name=f"decoder-{i}", daemon=True).start()

    def get(self, path: str):
        """Return a Clip, FAILED, or None if not loaded yet."""
        with self._lock:
            clip = self._clips.get(path)
            if clip is not None:
                self._clips.move_to_end(path)
            return clip

    def request(self, path: str) -> None:
        with self._lock:
            if path in self._clips or path in self._pending:
                return
            self._pending.add(path)
        self._q.put(path)

    def invalidate(self, path: str) -> None:
        with self._lock:
            clip = self._clips.pop(path, None)
            if isinstance(clip, Clip):
                self._bytes -= clip.data.nbytes

    def load_now(self, path: str):
        """Blocking load (tests / tools only)."""
        self._store(path, self._decode(path))
        return self.get(path)

    def stats(self) -> dict:
        with self._lock:
            return {
                "clips": sum(1 for c in self._clips.values() if isinstance(c, Clip)),
                "mb": round(self._bytes / 1048576, 1),
                "budget_mb": self.budget // 1048576,
                "pending": len(self._pending),
                "loaded_total": self.loaded,
                "failed_total": self.failed,
            }

    def _decode(self, path: str):
        try:
            return Clip(path, decode_file(path, self.normalize_lufs))
        except Exception as e:  # noqa: BLE001 - any decode problem means "skip this file"
            log.error("decode failed for %s: %s", path, e)
            return FAILED

    def _store(self, path: str, clip) -> None:
        with self._lock:
            self._pending.discard(path)
            old = self._clips.pop(path, None)
            if isinstance(old, Clip):
                self._bytes -= old.data.nbytes
            self._clips[path] = clip
            if isinstance(clip, Clip):
                self.loaded += 1
                self._bytes += clip.data.nbytes
                while self._bytes > self.budget and len(self._clips) > 1:
                    _, evicted = self._clips.popitem(last=False)
                    if isinstance(evicted, Clip):
                        self._bytes -= evicted.data.nbytes
            else:
                self.failed += 1

    def _worker(self) -> None:
        while True:
            path = self._q.get()
            self._store(path, self._decode(path))
