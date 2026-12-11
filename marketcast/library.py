"""Media categories (folders of audio) with persistent, peekable rotations."""
from __future__ import annotations

import logging
import os
import random

log = logging.getLogger(__name__)

AUDIO_EXTS = {".wav", ".mp3", ".mp2", ".flac", ".aac", ".m4a", ".ogg", ".opus", ".aif", ".aiff"}


class Category:
    """A rotation over every audio file found in one or more folders.

    `position` is an ever-increasing play counter. The file at any position is
    deterministic (even in shuffle mode), so the prefetcher can peek() ahead and
    preload exactly what take() will return later.
    """

    def __init__(self, name: str, dirs: list[str], mode: str = "sequential", cache=None):
        self.name = name
        self.dirs = dirs
        self.mode = mode
        self.cache = cache
        self.files: list[str] = []
        self.position = 0
        self._mtimes: dict[str, float] = {}
        self.rescan()

    def rescan(self) -> None:
        found: dict[str, float] = {}
        for d in self.dirs:
            try:
                if os.path.isfile(d):
                    found[d] = os.stat(d).st_mtime
                    continue
                with os.scandir(d) as it:
                    for entry in it:
                        if entry.name.startswith(".") or not entry.is_file():
                            continue
                        if os.path.splitext(entry.name)[1].lower() in AUDIO_EXTS:
                            found[entry.path] = entry.stat().st_mtime
            except FileNotFoundError:
                continue
        if self.cache is not None:
            for path, mtime in found.items():
                old = self._mtimes.get(path)
                if old is not None and old != mtime:
                    self.cache.invalidate(path)
        if set(found) != set(self._mtimes):
            log.info("category %s: %d files in %s", self.name, len(found), self.dirs)
        self._mtimes = found
        self.files = sorted(found)

    def _at(self, position: int) -> str | None:
        n = len(self.files)
        if n == 0:
            return None
        cycle, i = divmod(position, n)
        if self.mode == "shuffle" and n > 1:
            order = list(range(n))
            random.Random(f"{self.name}:{cycle}").shuffle(order)
            return self.files[order[i]]
        return self.files[i]

    def peek(self, count: int = 1, skip: int = 0) -> list[str]:
        out = []
        for k in range(skip, skip + count):
            p = self._at(self.position + k)
            if p:
                out.append(p)
        return out

    def take(self, count: int = 1) -> list[str]:
        items = self.peek(count)
        self.position += len(items)
        return items
