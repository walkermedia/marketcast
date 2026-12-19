"""Hour mixdown: planning (no repeats, fill, boundaries) and an exactly timed render."""
import os
import wave

import numpy as np
import pytest

from onair.mixdown import Planner, Song, artist_names, norm_title, render_hour


def song(cart, artist, title, length=200.0, typ="standard", fade=6.0):
    ana = {"duration": length, "cue_in": 0.0, "segue": length - fade, "cue_out": length}
    return Song(cart, f"/x/{cart}.wav", title, artist, typ, ana)


def test_names():
    assert norm_title("Happy Xmas (War Is Over)") == norm_title("Happy Christmas")
    assert norm_title("The Christmas Song") == norm_title("Christmas Song")
    assert artist_names("Pentatonix f/Whitney Houston") == {"pentatonix", "whitney houston"}
    assert artist_names("Rod Stewart & Michael Buble") & artist_names("Michael Buble")


def lib(n=40):
    songs = {f"S{i:03d}": song(f"S{i:03d}", f"Artist {i}", f"Title {i}") for i in range(n)}
    songs["DUP1"] = song("DUP1", "Artist 1 & Guest", "Another One")
    return songs


def entries(*carts):
    return [{"cart": c, "title": "", "artist": "", "type": "standard"} for c in carts]


def test_repeats_in_an_hour_are_replaced_and_missing_songs_filled():
    songs = lib()
    p = Planner(songs, target=16 * 194.0, max_stretch=0.025)
    carts = [f"S{i:03d}" for i in range(1, 16)] + ["DUP1"]           # DUP1 shares "Artist 1"
    carts[5] = "NOPE"                                                   # not in the library
    items = p.plan_hour(entries(*carts), None, None)
    names = [x for it in items for x in it["song"].akeys]
    assert len(names) == len(set(names))
    titles = [it["song"].tkey for it in items]
    assert len(titles) == len(set(titles))
    notes = [it["note"] for it in items]
    assert any("not in the library" in n for n in notes) and any("repeats" in n for n in notes)
    assert abs(p.rate(items) - 1) <= 0.025


def test_short_hour_is_filled_and_long_hour_trimmed():
    songs = lib()
    p = Planner(songs, target=3230.0, max_stretch=0.025)
    short = p.plan_hour(entries(*[f"S{i:03d}" for i in range(10)]), None, None)
    assert any(it["note"] == "added to fill the hour" for it in short)
    assert abs(p.rate(short) - 1) <= 0.025
    long = p.plan_hour(entries(*[f"S{i:03d}" for i in range(10, 32)]), None, None)
    assert abs(p.rate(long) - 1) <= 0.025
    assert long[0]["song"].cart == "S010"                                # never drops the first song


def test_hour_boundaries_dont_repeat_in_the_loop():
    songs = lib()
    p = Planner(songs, target=16 * 194.0, max_stretch=0.025)
    log = {0: entries(*[f"S{i:03d}" for i in range(16)]),
           1: entries(*([f"S{i:03d}" for i in range(16, 31)] + ["S000"]))}   # ends on hour 0's first song
    plan = p.plan(log, [0, 1])
    assert not plan[1][-1]["song"].clashes(plan[0][0]["song"])
    assert not plan[0][-1]["song"].clashes(plan[1][0]["song"])


def _tone(path, secs, freq, sr=44100):
    t = np.arange(int(secs * sr)) / sr
    x = 0.3 * np.sin(2 * np.pi * freq * t)
    fade = np.ones_like(x)
    n = int(4 * sr)
    fade[-n:] = np.linspace(1, 0, n) ** 2                                # a fade-out ending
    pcm = (np.repeat((x * fade)[:, None], 2, axis=1) * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(2), w.setsampwidth(2), w.setframerate(sr)
        w.writeframes(pcm.tobytes())


@pytest.mark.skipif(not os.environ.get("FFMPEG_BIN") and os.system("ffmpeg -version >NUL 2>&1") != 0,
                    reason="needs ffmpeg")
def test_render_is_exactly_the_target_length(tmp_path):
    from onair.library import analyze_samples, probe
    items = []
    for i, f in enumerate((220, 330, 440)):
        pth = str(tmp_path / f"T{i}.wav")
        _tone(pth, 30, f)
        _, x = probe(pth)
        items.append({"song": Song(f"T{i}", pth, f"Tone {i}", f"Gen {i}", "", analyze_samples(x)), "note": ""})
    target = Planner.length(items) / 1.02                               # needs a 2 % slow-down
    out = str(tmp_path / "hour.wav")
    info = render_hour(items, target, out, 44100, -17.5, -1.2, 2.0)
    with wave.open(out) as w:
        assert w.getnframes() == int(round(target * 44100))
    assert info["peak_db"] <= -1.0
    assert abs(info["rate"] - 1.02) < 1e-6
    assert items[1]["start_s"] > 0 and items[2]["start_s"] > items[1]["start_s"]
