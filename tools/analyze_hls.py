"""Decode an HLS playlist (or any audio) and print a timeline of the dominant
tones and their levels — handy for QA with the tone-based test media.

  python tools/analyze_hls.py http://localhost:8080/hls/kabc/index.m3u8
"""
from __future__ import annotations

import os
import subprocess
import sys
import urllib.request

import numpy as np

FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
SR = 48000


def _decode_one(src: str) -> np.ndarray:
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-i", src, "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]
    return np.frombuffer(subprocess.run(cmd, check=True, capture_output=True).stdout, dtype="<f4")


def decode(src: str) -> np.ndarray:
    """Live playlists never end, so decode every listed segment instead of the playlist."""
    if not src.split("?")[0].endswith(".m3u8"):
        return _decode_one(src)
    if src.startswith(("http://", "https://")):
        text = urllib.request.urlopen(src, timeout=10).read().decode()
    else:
        with open(src, encoding="utf-8") as f:
            text = f.read()
    segs = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    base = src.rsplit("/", 1)[0] if "/" in src else "."
    if not src.startswith("http"):
        base = os.path.dirname(os.path.abspath(src))
    parts = [_decode_one(s if s.startswith("http") else
                         (f"{base}/{s}" if src.startswith("http") else os.path.join(base, s))) for s in segs]
    return np.concatenate(parts) if parts else np.zeros(0, np.float32)


def peaks(win: np.ndarray, floor_db: float = -45):
    spec = np.abs(np.fft.rfft(win * np.hanning(len(win)))) / (len(win) / 4)
    freqs = np.fft.rfftfreq(len(win), 1 / SR)
    out = []
    for i in np.argsort(spec)[::-1][:12]:
        db = 20 * np.log10(spec[i] + 1e-12)
        f = round(freqs[i] / 50) * 50
        if db > floor_db and all(abs(f - o[0]) > 60 for o in out):
            out.append((f, round(db)))
    return sorted(out)


def timeline(x: np.ndarray, step: float = 0.25):
    n = int(SR * step)
    rows = []
    for i in range(0, len(x) - n, n):
        rows.append((i / SR, tuple(peaks(x[i:i + n]))))
    # collapse runs with the same set of frequencies
    out, prev = [], None
    for t, p in rows:
        key = tuple(f for f, _ in p)
        if key != prev:
            out.append((t, p))
            prev = key
    return out


if __name__ == "__main__":
    for t, p in timeline(decode(sys.argv[1])):
        desc = ", ".join(f"{f}Hz@{db}dB" for f, db in p) or "silence"
        print(f"{t:8.2f}s  {desc}")
