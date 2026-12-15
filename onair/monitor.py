"""Listen-in stream: the program output as MP3 over HTTP (/listen.mp3), for checking
what's on air from a browser. ffmpeg only runs while someone is listening."""
from __future__ import annotations

import logging
import queue
import subprocess
import threading

import numpy as np

from marketcast.audio import FFMPEG

log = logging.getLogger("onair.monitor")


class Monitor:
    def __init__(self, bitrate: str = "128k"):
        self.bitrate = bitrate
        self.lock = threading.Lock()
        self.listeners: list[queue.Queue] = []
        self.proc = None

    def _start(self):
        self.proc = subprocess.Popen(
            [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar", "48000", "-ac", "2",
             "-i", "pipe:0", "-c:a", "libmp3lame", "-b:a", self.bitrate, "-f", "mp3", "-flush_packets", "1", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        threading.Thread(target=self._read, args=(self.proc,), daemon=True, name="monitor").start()

    def _read(self, proc):
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            with self.lock:
                for q in self.listeners:
                    try:
                        q.put_nowait(chunk)
                    except queue.Full:
                        pass

    def feed(self, block: np.ndarray) -> None:
        if not self.listeners or self.proc is None:
            return
        try:
            self.proc.stdin.write((np.clip(block, -1, 1) * 32767).astype("<i2").tobytes())
        except (BrokenPipeError, OSError, ValueError):
            self.proc = None

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=400)
        with self.lock:
            self.listeners.append(q)
            if self.proc is None or self.proc.poll() is not None:
                self._start()
        return q

    def unsubscribe(self, q) -> None:
        with self.lock:
            if q in self.listeners:
                self.listeners.remove(q)
            if not self.listeners and self.proc:
                try:
                    self.proc.stdin.close()
                    self.proc.kill()
                except OSError:
                    pass
                self.proc = None

    @property
    def count(self) -> int:
        return len(self.listeners)
