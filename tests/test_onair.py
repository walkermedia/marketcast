"""onair: library analysis, scheduler, GSelector import, playout (simulated clock)."""
from __future__ import annotations

import datetime as dt
import os
import re
import random
import subprocess
import time
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from marketcast.audio import FFMPEG
from onair.db import DB
from onair.gselector import Importer, parse, parse_length, to_items
from onair.library import Library, analyze_samples, guess_from_name
from onair.logs import LogStore, parse_clock_time
from onair.player import SR, Player
from onair.scheduler import Scheduler, norm_artist

TZ = ZoneInfo("America/New_York")


def tone(path, freq, secs, fade=3.0, title=None, artist=None, extra=()):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    meta = []
    if title:
        meta += ["-metadata", f"title={title}"]
    if artist:
        meta += ["-metadata", f"artist={artist}"]
    for k, v in extra:
        meta += ["-metadata", f"{k}={v}"]
    af = f"afade=t=out:st={secs - fade}:d={fade}" if fade else "anull"
    subprocess.run([FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=f={freq}:d={secs}:sample_rate=48000", "-af", f"volume=0.5,{af}", *meta,
                    "-ac", "2", "-b:a", "128k", path], check=True)


@pytest.fixture(scope="module")
def music(tmp_path_factory):
    root = tmp_path_factory.mktemp("music")
    f = 300
    for i in range(6):
        tone(str(root / "Power" / f"1000{i} Power Artist {i} - Hit {i}.mp3"), f + i * 20, 10, title=f"Hit {i}",
             artist=f"Power Artist {i}", extra=[("TSRC", f"USX1{i:07d}")])
    for i in range(4):
        tone(str(root / "Gold" / f"2000{i}.mp3"), 600 + i * 20, 9, title=f"Oldie {i}", artist=f"Gold Artist {i % 2}")
    tone(str(root / "IDs" / "id1.mp3"), 1000, 3, fade=0, title="Legal ID", artist="Station")
    return str(root)


@pytest.fixture
def station(music, tmp_path):
    db = DB(str(tmp_path / "onair.db"))
    db.save_settings({"timezone": TZ.key})
    lib = Library(db, music)
    lib.scan()
    logs = LogStore(db, TZ)
    sch = Scheduler(db, logs, random.Random(1))
    return db, lib, logs, sch


# ------------------------------------------------------------------ library
def test_analysis_finds_fade_and_silence():
    sr = 8000
    t = np.arange(sr * 10) / sr
    x = 0.5 * np.sin(2 * np.pi * 440 * t).astype(np.float32)
    x[: sr // 2] = 0                                   # 0.5 s leading silence
    fade = np.linspace(1, 0, sr * 3)
    x[sr * 6: sr * 9] *= fade                          # 3 s fade from 6 s
    x[sr * 9:] = 0
    a = analyze_samples(x)
    assert 0.4 <= a["cue_in"] <= 0.55
    assert 6.5 < a["segue"] < 8.6                      # segue lands inside the fade
    assert 8.5 < a["cue_out"] <= 9.05
    assert a["loudness_db"] < -5 and len(a["envelope"]) == 100


def test_name_guessing():
    assert guess_from_name("12345 The Band - Song Title") == ("The Band", "Song Title")
    assert guess_from_name("50 Cent - In Da Club") == ("50 Cent", "In Da Club")
    assert guess_from_name("Just A Title") == (None, "Just A Title")


def test_scan_reads_tags_categories_and_ids(station):
    db, lib, *_ = station
    rows = {r["title"]: r for r in db.q("SELECT * FROM songs")}
    assert len(rows) == 11
    hit = rows["Hit 2"]
    assert hit["artist"] == "Power Artist 2" and hit["category"] == "Power" and hit["isrc"] == "USX10000002"
    assert hit["ext_id"] == "10002"                     # from the file name
    assert rows["Oldie 1"]["ext_id"] == "20001"
    assert 6 < hit["segue"] < hit["cue_out"] <= 10.05 and hit["analyzed"] == 1
    cats = {c["name"]: c for c in db.q("SELECT * FROM categories")}
    assert cats["IDs"]["kind"] == "imaging" and cats["Power"]["kind"] == "music"
    # a rescan with nothing changed does no work
    st = lib.scan()
    assert st["new"] == 0 and st["changed"] == 0


def test_song_update_validates_markers(station):
    db, lib, *_ = station
    sid = db.one("SELECT id FROM songs WHERE title = 'Hit 0'")["id"]
    with pytest.raises(ValueError):
        lib.update(sid, {"segue": 99})
    s = lib.update(sid, {"intro": 2.5, "segue": 7})
    assert s["intro"] == 2.5 and s["segue"] == 7 and s["markers_locked"] == 1
    s = lib.update(sid, {"category": "Recurrent"})
    assert s["category"] == "Recurrent" and s["category_locked"] == 1
    assert db.one("SELECT 1 FROM categories WHERE name = 'Recurrent'")


# ------------------------------------------------------------------ scheduler
def test_artist_normalising():
    assert norm_artist("The Beatles") == norm_artist("Beatles")
    assert norm_artist("Calvin Harris feat. Rihanna") == norm_artist("Calvin Harris")


def test_generate_day_respects_separation(station):
    db, lib, logs, sch = station
    sch.save_clock("Hot", [{"type": "category", "category": "IDs", "at": "00:00", "timing": "soft"},
                           {"type": "category", "category": "Power"}, {"type": "category", "category": "Gold"},
                           {"type": "category", "category": "Power"}])
    sch.save_grid([["Hot"] * 24 for _ in range(7)])
    day = "2026-12-20"
    res = sch.generate_day(day)
    items = logs.items(day)
    assert res["songs"] == len(items) > 24 * 4         # hours are topped up to fill
    assert all(i["type"] == "song" for i in items)
    firsts = [i for i in items if i["timing"] == "soft"]
    assert len(firsts) == 24 and all(i["category"] == "IDs" for i in firsts)
    assert all(abs(i["sched"] - h * 3600) < 1 for h, i in enumerate(firsts))
    # with 6 Power songs at ~8 s each, the same title never airs twice in a row in Power
    power = [i["song_id"] for i in items if i["category"] == "Power"]
    assert all(a != b for a, b in zip(power, power[1:]))
    # Gold: two artists over four songs; consecutive Gold picks alternate artists where possible
    gold = [i["artist"] for i in items if i["category"] == "Gold"][:6]
    assert len(set(gold)) == 2


def test_builtin_clock_when_none_set_up(station):
    db, lib, logs, sch = station
    slots = sch.builtin_clock()
    assert slots[0]["category"] == "IDs" and {s["category"] for s in slots[1:]} == {"Power", "Gold"}


def test_rename_category_carries_songs_and_clocks(station):
    db, lib, logs, sch = station
    sch.save_clock("C", [{"type": "category", "category": "Gold"}])
    sch.save_category({"name": "Classics", "kind": "music", "artist_sep_min": 30, "title_sep_min": 120},
                      old_name="Gold")
    assert db.one("SELECT COUNT(*) AS n FROM songs WHERE category = 'Classics'")["n"] == 4
    assert sch.clocks()[0]["slots"][0]["category"] == "Classics"


# ------------------------------------------------------------------ GSelector
GS_CSV = """Air Time,Song ID,Title,Artist,Length,Category
14:00:00,10001,Hit 1,Power Artist 1,0:10,P
14:00:10,99999,Not Here,Nobody,3:30,P
14:03:40,,STOPSET,,2:00,
14:05:40,20002,Oldie 2,Gold Artist 0,0:09,G
15:00:00,10003,Hit 3,Power Artist 3,0:10,P
"""

GS_FIXED = """\
14:00:00 10001    Hit 1                          Power Artist 1                 00:10
14:00:10          Oldie 3                        Gold Artist 1                  00:09
"""

GS_XML = """<?xml version="1.0"?><Log><Hour n="14"><Event><AirTime>14:00:00</AirTime><CutID>10004</CutID>
<Title>Hit 4</Title><Artist>Power Artist 4</Artist><Runtime>0:10</Runtime></Event>
<Event AirTime="14:00:10" CutID="20000" Title="Oldie 0" Artist="Gold Artist 0"/></Hour></Log>"""


def test_gselector_delimited_with_header(station):
    db, lib, logs, sch = station
    s = db.settings()["gselector"]
    items, summ = to_items(parse(GS_CSV, s), db, s)
    assert summ["songs"] == 4 and summ["matched"] == 3 and summ["unmatched_count"] == 1
    assert summ["breaks"] == 1
    assert [i["type"] for i in items] == ["song", "song", "cue", "song", "song"]
    assert items[0]["timing"] == "soft" and items[4]["timing"] == "soft" and items[3].get("timing") is None
    assert items[2]["data"]["action"] == "break" and items[2]["sched"] == 14 * 3600 + 220
    assert items[1]["song_id"] is None and items[1]["data"]["unmatched"]


def test_gselector_fixed_and_xml(station):
    db, lib, logs, sch = station
    s = {**db.settings()["gselector"], "format": "fixed",
         "fixed_columns": "time:0-8, id:9-17, title:18-49, artist:49-80, length:80-86"}
    items, summ = to_items(parse(GS_FIXED, s), db, s)
    assert summ["matched"] == 2 and items[1]["title"] == "Oldie 3"          # matched by artist + title
    s = {**db.settings()["gselector"], "format": "auto"}
    items, summ = to_items(parse(GS_XML, s), db, s)
    assert summ["matched"] == 2 and [i["title"] for i in items] == ["Hit 4", "Oldie 0"]


def test_gselector_drop_folder_import(station, tmp_path):
    db, lib, logs, sch = station
    folder = tmp_path / "logs"
    folder.mkdir()
    (folder / "WOAF20261221.txt").write_text(GS_CSV)
    db.save_settings({"gselector": {"folder": str(folder), "pattern": "WOAF{YYYY}{MM}{DD}*"}})
    imp = Importer(db, logs)
    res = imp.try_day("2026-12-21", started=False)
    assert res and res["songs"] == 4
    assert logs.days("2026-12-21", 1)[0]["source"] == "gselector"
    assert imp.try_day("2026-12-21", started=False) is None                   # unchanged file: nothing to do


def test_parse_helpers():
    assert parse_length("3:25") == 205 and parse_length("205000") == 205 and parse_length("") is None
    assert parse_clock_time("2:03:30 PM") == 14 * 3600 + 3 * 60 + 30 and parse_clock_time("00:15") == 900


# ------------------------------------------------------------------ playout
class Sim:
    """Runs the player in simulated time, decoding as it asks."""

    def __init__(self, db, lib, logs, t0):
        self.t0 = t0
        self.p = Player(db, logs, lib, clock=lambda: self.t0 + self.p.frames / SR)
        self.cues = []
        self.p.on_cue = self.cues.append

    def run(self, seconds: float, block: int = 960) -> np.ndarray:
        out = []
        for _ in range(int(seconds * SR / block)):
            while not self.p._prefetch_q.empty():
                self.p.decode_now(self.p._prefetch_q.get())
            out.append(self.p.render(block))
        return np.concatenate(out) if out else np.zeros((0, 2), np.float32)


def day_epoch(day, sec):
    d = dt.date.fromisoformat(day)
    return dt.datetime(d.year, d.month, d.day, tzinfo=TZ).timestamp() + sec


def songs(db, *titles):
    return [db.one("SELECT * FROM songs WHERE title = ?", (t,)) for t in titles]


def load(logs, day, rows):
    items = []
    for r in rows:
        if "type" in r:
            items.append(r)
        else:
            items.append({"type": "song", "song_id": r["id"], "title": r["title"], "artist": r["artist"]})
    logs.replace_day(day, items, "manual", now=day_epoch(day, 0) - 10)


def test_plays_in_order_with_overlapping_segues(station):
    db, lib, logs, sch = station
    day = "2026-12-22"
    a, b, c = songs(db, "Hit 0", "Hit 1", "Oldie 0")
    load(logs, day, [a, b, c])
    sim = Sim(db, lib, logs, day_epoch(day, 10))
    overlap = False
    for _ in range(int(30 / 0.02)):
        sim.run(0.02)
        if len(sim.p.voices) == 2:
            overlap = True
    assert overlap                                          # the next song started under the fade
    plays = db.q("SELECT * FROM plays ORDER BY started")
    assert [p["title"] for p in plays] == ["Hit 0", "Hit 1", "Oldie 0"]
    assert plays[0]["ended_by"] == "complete" and plays[0]["isrc"] == "USX10000000"   # aired in full, under Hit 1
    # Hit 0 handed over at its segue, so Hit 1 started well before Hit 0's 10 s were up
    assert 6 < plays[1]["started"] - plays[0]["started"] < 9.6
    states = [i["state"] for i in logs.items(day)]
    assert states[:2] == ["played", "played"]


def test_notes_cues_stop_and_unmatched(station):
    db, lib, logs, sch = station
    day = "2026-12-23"
    a, b = songs(db, "Hit 2", "Hit 3")
    load(logs, day, [a, {"type": "note", "title": "Say the weather"}, {"type": "song", "title": "Ghost", "song_id": None},
                     {"type": "cue", "title": "Break", "data": {"action": "break"}}, b,
                     {"type": "stop", "title": "End of show"}, a])
    sim = Sim(db, lib, logs, day_epoch(day, 10))
    sim.run(25)
    time.sleep(0.05)                                        # cue callbacks run on their own thread
    assert [c["title"] for c in sim.cues] == ["Break"]
    st = [i["state"] for i in logs.items(day)]
    assert st == ["played", "played", "skipped", "played", "played", "played", "pending"]
    assert not sim.p.running and "End of show" in sim.p.stopped_reason
    sim.p.request("play")
    sim.run(2)
    assert logs.items(day)[-1]["state"] == "playing"


def test_soft_time_skips_to_the_hour(station):
    db, lib, logs, sch = station
    day = "2026-12-24"
    a, b, c, d = songs(db, "Hit 0", "Hit 1", "Hit 2", "Hit 3")
    load(logs, day, [a, b, c, {**{"type": "song", "song_id": d["id"], "title": d["title"]},
                                "sched": 3600, "timing": "soft"}])
    sim = Sim(db, lib, logs, day_epoch(day, 3600 - 12))     # 12 s before the hour
    sim.run(22)
    titles = [p["title"] for p in db.q("SELECT title FROM plays ORDER BY started")]
    assert titles == ["Hit 0", "Hit 1", "Hit 3"]            # Hit 2 skipped to make the hour
    assert [i["state"] for i in logs.items(day)][2] == "skipped"


def test_hard_time_cuts_in(station):
    db, lib, logs, sch = station
    day = "2026-12-25"
    a, b, c = songs(db, "Oldie 0", "Oldie 1", "Legal ID")
    load(logs, day, [a, b, {"type": "song", "song_id": c["id"], "title": "Legal ID", "sched": 7200 + 4, "timing": "hard"}])
    db.save_settings({"hard_fade_s": 0.5})
    sim = Sim(db, lib, logs, day_epoch(day, 7200))
    sim.run(6)
    plays = db.q("SELECT * FROM plays ORDER BY started")
    assert [p["title"] for p in plays][:2] == ["Oldie 0", "Legal ID"]
    assert plays[0]["ended_by"] == "hard-time"
    assert abs(plays[1]["started"] - day_epoch(day, 7204)) < 0.002              # to the millisecond
    assert logs.items(day)[1]["state"] == "skipped"


def test_next_and_manual_mode_and_live_edits(station):
    db, lib, logs, sch = station
    day = "2026-12-26"
    a, b, c, d = songs(db, "Hit 4", "Hit 5", "Oldie 2", "Oldie 3")
    load(logs, day, [a, b, c])
    sim = Sim(db, lib, logs, day_epoch(day, 50))
    sim.run(1)
    first = sim.p.pointer
    # live edit: put Oldie 3 next, then remove Hit 5
    it = logs.insert({"type": "song", "song_id": d["id"], "title": d["title"]}, after_id=first["id"])
    logs.delete(logs.items(day)[2]["id"])                   # Hit 5
    sim.p.request("next")
    sim.run(1.5)
    assert sim.p.pointer["id"] == it["id"]
    db.save_settings({"mode": "manual"})
    sim.run(10)
    assert sim.p.waiting and sim.p.pointer["id"] == it["id"]   # waits for Play after the song
    sim.p.request("play")
    sim.run(1)
    assert sim.p.pointer["title"] == "Oldie 2"
    db.save_settings({"mode": "auto"})
    titles = [p["title"] for p in db.q("SELECT title FROM plays ORDER BY started")]
    assert titles == ["Hit 4", "Oldie 3", "Oldie 2"]
    assert db.one("SELECT ended_by FROM plays WHERE title = 'Hit 4'")["ended_by"] == "skip"


def test_auto_fill_when_no_log(station):
    db, lib, logs, sch = station
    day = "2026-12-27"
    logs.ensure_day = lambda d: sch.generate_day(d)
    sim = Sim(db, lib, logs, day_epoch(day, 3 * 3600 + 5))
    logs.next_pending(None, day)                            # what the station's housekeeping does
    sim.run(3)
    assert sim.p.main is not None
    assert sim.p.pointer["day"] == day and sim.p.pointer["sched"] is not None
    assert abs(sim.p.pointer["sched"] - 3 * 3600) < 60       # jumped to this hour's soft start


def test_levels_and_limiter(station):
    db, lib, logs, sch = station
    day = "2026-12-28"
    load(logs, day, songs(db, "Hit 0"))
    sim = Sim(db, lib, logs, day_epoch(day, 10))
    out = sim.run(4)
    assert np.max(np.abs(out)) <= 1.0
    assert np.sqrt(np.mean(out[SR:] ** 2)) > 0.05             # audible


def test_log_songs_found_after_files_arrive(station, tmp_path):
    db, lib, logs, sch = station
    from onair.gselector import rematch
    s = db.settings()["gselector"]
    text = "Air Time,Song ID,Title,Artist\n10:00:00,10005,Hit 5,Power Artist 5\n10:03:00,55555,Late Song,Late Artist\n"
    items, summ = to_items(parse(text, s), db, s)
    assert summ["unmatched_count"] == 1
    logs.replace_day("2026-12-29", items, "gselector", now=day_epoch("2026-12-29", 0))
    tone(os.path.join(lib.root, "Power", "55555 Late Artist - Late Song.mp3"), 500, 4, title="Late Song", artist="Late Artist")
    try:
        lib.on_change = lambda: rematch(db, logs)
        lib.scan()
        late = [i for i in logs.items("2026-12-29") if i["title"] == "Late Song"][0]
        assert late["song_id"] and late["category"] == "Power"
    finally:
        os.remove(os.path.join(lib.root, "Power", "55555 Late Artist - Late Song.mp3"))


def test_upload_saves_analyses_and_guards(station, tmp_path):
    import io
    db, lib, logs, sch = station
    src = str(tmp_path / "src" / "20001 New Artist - Fresh Song.mp3")
    tone(src, 520, 6, title="Fresh Song", artist="New Artist")
    data = open(src, "rb").read()
    made = []
    try:
        r = lib.save_upload("New Music", "../../20001 New Artist - Fresh Song.mp3", io.BytesIO(data), len(data))
        made.append(os.path.join(lib.root, "New Music"))
        assert r["path"] == "New Music/20001 New Artist - Fresh Song.mp3" and not r["replaced"]
        song = lib.get(r["id"])
        assert song["title"] == "Fresh Song" and song["category"] == "New Music" and song["ext_id"] == "20001"
        assert song["analyzed"] and song["segue"] and abs(song["duration"] - 6) < 0.2
        assert db.one("SELECT kind FROM categories WHERE name = 'New Music'")["kind"] == "music"
        assert not [n for n in os.listdir(made[0]) if n.startswith(".upload-")]
        with pytest.raises(FileExistsError):
            lib.save_upload("New Music", "20001 New Artist - Fresh Song.mp3", io.BytesIO(data), len(data))
        assert lib.save_upload("New Music", "20001 New Artist - Fresh Song.mp3", io.BytesIO(data), len(data),
                               replace=True)["replaced"]
        with pytest.raises(ValueError, match="not an audio file"):
            lib.save_upload("New Music", "notes.txt", io.BytesIO(b"x"), 1)
        with pytest.raises(ValueError, match="couldn't be read"):
            lib.save_upload("New Music", "broken.mp3", io.BytesIO(b"not audio" * 100), 900)
        assert not os.path.exists(os.path.join(made[0], "broken.mp3"))
        assert not db.one("SELECT id FROM songs WHERE path = 'New Music/broken.mp3'")
        with pytest.raises(ValueError, match="part-way"):
            lib.save_upload("New Music", "short.mp3", io.BytesIO(data[:100]), len(data))
        assert not [n for n in os.listdir(made[0]) if n.startswith(".upload-") or n == "short.mp3"]
        with pytest.raises(ValueError):
            lib.save_upload("..", "x.mp3", io.BytesIO(data), len(data))
    finally:
        import shutil
        for d in made:
            shutil.rmtree(d, ignore_errors=True)


def test_runs_as_music_folder_owner(monkeypatch):
    from onair import __main__ as m
    st = type("S", (), {})
    def fake_stat(uid, gid):
        s = st(); s.st_uid, s.st_gid = uid, gid
        return lambda p: s
    monkeypatch.delenv("ONAIR_UID", raising=False); monkeypatch.delenv("ONAIR_GID", raising=False)
    monkeypatch.setattr(m.os, "stat", fake_stat(1000, 1000))
    assert m._run_as("/music") == (1000, 1000, False)        # a person's folder: run as them
    monkeypatch.setattr(m.os, "stat", fake_stat(0, 0))
    assert m._run_as("/music") == (10001, 10001, True)       # root's folder: take it over
    monkeypatch.setenv("ONAIR_UID", "1234")
    assert m._run_as("/music") == (1234, 1234, True)
    monkeypatch.setattr(m.os, "stat", fake_stat(1000, 50))
    assert m._run_as("/music") == (1234, 1234, False)


def test_wideorbit_cart_ids_in_file_names():
    from onair.db import DEFAULT_SETTINGS
    rx = DEFAULT_SETTINGS["id_from_filename"]
    for stem, want in (("DA1127 Hall & Oates - Jingle Bell Rock", "DA1127"), ("DA1127", "DA1127"),
                       ("30006 Ada Wilde - Silver Road", "30006"), ("A1234_Song", "A1234"),
                       ("KANSAS - Carry On", None), ("U2 - One", None), ("Hall & Oates - Kiss On My List", None),
                       ("1999 - Prince", "1999")):
        m = re.match(rx, stem)
        assert (m.group(1) if m else None) == want, stem
    assert guess_from_name("DA1127 Hall & Oates - Jingle Bell Rock") == ("Hall & Oates", "Jingle Bell Rock")
