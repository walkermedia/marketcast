"""Generate tone-based test media so every element is identifiable by frequency.

  python tools/make_test_media.py OUT_DIR [market ...]

network.mp3          440 Hz          (the "ChannelQ" feed)
<m>/liners/*.wav     900 / 950 Hz    3 s
<m>/legal_ids/*.wav  1500 Hz         4 s
<m>/spots/*.wav      2000/2200/2400  5 s each
_shared/promos       2600 Hz         4 s
_shared/fill         300 Hz          3 s
"""
from __future__ import annotations

import os
import subprocess
import sys

FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")


def tone(path: str, freq: float, secs: float, amp: float = 0.4, codec: list[str] | None = None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    src = f"sine=frequency={freq}:sample_rate=48000:duration={secs}"
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", src,
           "-af", f"volume={amp},aformat=channel_layouts=stereo"] + (codec or []) + [path]
    subprocess.run(cmd, check=True)


def main():
    out = sys.argv[1]
    markets = sys.argv[2:] or ["kabc", "wxyz", "kdal"]
    tone(os.path.join(out, "network.mp3"), 440, 600, codec=["-c:a", "libmp3lame", "-b:a", "128k"])
    tone(os.path.join(out, "_shared/promos/promo1.wav"), 2600, 4)
    tone(os.path.join(out, "_shared/fill/bed1.wav"), 300, 3)
    tone(os.path.join(out, "_shared/fallback/fallback1.wav"), 200, 10)
    for m in markets:
        tone(os.path.join(out, m, "liners/liner1.wav"), 900, 3)
        tone(os.path.join(out, m, "liners/liner2.wav"), 950, 3)
        tone(os.path.join(out, m, "legal_ids/id1.wav"), 1500, 4)
        for i, f in enumerate((2000, 2200, 2400), 1):
            tone(os.path.join(out, m, f"spots/spot{i}.wav"), f, 5)
    print(f"test media written to {out}")


if __name__ == "__main__":
    main()
