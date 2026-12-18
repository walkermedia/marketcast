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


def test_songs_from_an_older_build_get_their_cart_numbers(station):
    """An onair from before WideOrbit cart numbers saved 'MNX3127 Mariah Carey' as the artist and no ID.
    The files don't change, so the next scan must repair those rows itself, then find the log's songs."""
    db, lib, logs, sch = station
    from onair.gselector import rematch
    rel = "Power/MNX3127 Mariah Carey - All I Want For Christmas Is You.mp3"
    rel2 = "Power/DA1127 Hall & Oates - Jingle Bell Rock.mp3"
    tone(os.path.join(lib.root, rel), 450, 4)              # no tags: names come from the file name
    tone(os.path.join(lib.root, rel2), 470, 4)
    try:
        lib.scan()
        db.x("UPDATE songs SET ext_id = NULL, artist = 'MNX3127 Mariah Carey' WHERE path = ?", (rel,))
        db.x("UPDATE songs SET ext_id = NULL, artist = '', title = 'DA1127 Hall & Oates - Jingle Bell Rock' "
             "WHERE path = ?", (rel2,))                     # what the older build stored
        s = db.settings()["gselector"]
        text = ("Air Time,Song ID,Title,Artist\n10:06:00,MNX3127,All I Want For Christmas Is You,Mariah Carey\n"
                "10:10:00,DA1127,Jingle Bell Rock,Hall & Oates\n")
        items, summ = to_items(parse(text, s), db, s)
        assert summ["unmatched_count"] == 2
        logs.replace_day("2026-12-28", items, "gselector", now=day_epoch("2026-12-28", 0))
        lib.on_change = lambda: rematch(db, logs)
        lib.scan()
        a = db.one("SELECT * FROM songs WHERE path = ?", (rel,))
        b = db.one("SELECT * FROM songs WHERE path = ?", (rel2,))
        assert (a["ext_id"], a["artist"]) == ("MNX3127", "Mariah Carey")
        assert (b["ext_id"], b["artist"], b["title"]) == ("DA1127", "Hall & Oates", "Jingle Bell Rock")
        assert all(i["song_id"] for i in logs.items("2026-12-28") if i["type"] == "song")
    finally:
        lib.on_change = None
        for r in (rel, rel2):
            os.remove(os.path.join(lib.root, r))
        lib.scan()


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


def test_time_stretch_keeps_pitch_and_length():
    from onair.stretch import Stretcher
    t = np.arange(SR * 8) / SR
    x = 0.4 * np.sin(2 * np.pi * 440 * t) + 0.2 * np.sin(2 * np.pi * 110 * t) * (np.sin(2 * np.pi * 2 * t) > 0)
    d = (np.stack([x, x], 1) * 32767 * 0.8).astype(np.int16)
    s = Stretcher(d, 500, 1.0)
    assert np.abs(s.read(SR) - d[500:500 + SR] / 32768).max() < 1e-6       # rate 1: the input, untouched
    for r in (0.96, 1.04):
        s = Stretcher(d, 0, r)
        y = np.concatenate([s.read(960) for _ in range(int(7 * SR / r / 960))])
        assert abs(s.pos - 7 * SR) < 0.02 * SR                              # 7 s of input in 7/r s of output
        seg = y[2 * SR:3 * SR, 0]
        f = np.fft.rfftfreq(SR, 1 / SR)[np.argmax(np.abs(np.fft.rfft(seg * np.hanning(SR))))]
        assert abs(f - 440) < 2                                             # same pitch


@pytest.mark.parametrize("end", [55, 59])
def test_hour_format_lands_on_the_marks(station, end):
    db, lib, logs, sch = station
    day = "2026-12-26"
    # a short "hour": music from :00:10 to :00:55 (squeeze) or :00:59 (stretch); the songs need 46.75 s
    db.save_settings({"hours": {"on": True, "start": "00:10", "end": f"00:{end}", "max_stretch_pct": 6, "fade_s": 0.5}})
    try:
        rows = songs(db, "Hit 0", "Hit 1", "Hit 2", "Hit 3", "Hit 4")
        assert abs(sum(_pl(r, i == 4) for i, r in enumerate(rows)) - 46.75) < 0.01
        load(logs, day, rows)
        sim = Sim(db, lib, logs, day_epoch(day, 3600 * 5))        # 05:00:00, in the news hole
        audio = sim.run(end + 6)
        plays = db.q("SELECT * FROM plays ORDER BY started")
        assert [p["title"] for p in plays] == ["Hit 0", "Hit 1", "Hit 2", "Hit 3", "Hit 4"]
        assert abs(plays[0]["started"] - day_epoch(day, 3600 * 5 + 10)) < 0.002      # first song on the start mark
        assert np.abs(audio[: 10 * SR - 10]).max() < 1e-4                             # silence before it
        assert abs(plays[-1]["ended"] - day_epoch(day, 3600 * 5 + end)) < 0.03        # last song ends on the end mark
        assert np.abs(audio[int((end + 0.05) * SR):]).max() < 1e-4                    # and silence after
        on_air = sum(p["seconds"] for p in plays)
        assert on_air > 46.75 * 1.0 * (1 if end == 59 else 0.9)
        st = sim.p.status()
        assert st["idle"] == "hour"
        assert any("Hour end mark" in e["text"] for e in st["events"])
    finally:
        db.save_settings({"hours": {"on": False}})


def _pl(song, last):
    from onair.player import _play_len
    return _play_len(song, last)


def test_scheduler_fills_the_hour_window(station):
    db, lib, logs, sch = station
    sch.save_clock("Music", [{"type": "category", "category": "Power"}, {"type": "category", "category": "Gold"}])
    sch.save_grid([["Music"] * 24 for _ in range(7)])
    db.save_settings({"hours": {"on": True, "start": "00:10", "end": "01:50", "max_stretch_pct": 4}})
    try:
        day = "2026-12-27"
        sch.generate_day(day)
        items = logs.items(day)
        by_hour = {}
        for i in items:
            by_hour.setdefault(int(i["sched"] // 3600), []).append(i)
        assert sorted(by_hour) == list(range(24))
        lens = {s["id"]: s for s in db.q("SELECT * FROM songs")}
        from onair.player import _play_len
        for h, its in by_hour.items():
            assert its[0]["sched"] == h * 3600 + 10 and its[0]["timing"] == "soft"       # starts on the start mark
            need = sum(_play_len(lens[x["song_id"]], k == len(its) - 1) for k, x in enumerate(its))
            assert abs(need / 100 - 1) <= 0.04 + 1e-9, (h, need)                       # scalable to the 100 s window
        seq = [i for i in items]
        for a, b in zip(seq, seq[1:]):
            assert norm_artist(a["artist"]) != norm_artist(b["artist"]) or a["category"] == "Gold" and \
                len({x["artist"] for x in seq if x["category"] == "Gold"}) < 3
            assert a["title"] != b["title"]
    finally:
        db.save_settings({"hours": {"on": False}})


def test_hour_format_adds_or_drops_a_song_when_scaling_cant_fix_it(station):
    db, lib, logs, sch = station
    db.save_settings({"hours": {"on": True, "start": "00:10", "end": "00:55", "max_stretch_pct": 4, "fade_s": 0.5}})
    try:
        # three songs (~28 s) for a 45 s window: too short even at -4%, so the player adds one
        day = "2026-12-28"
        load(logs, day, songs(db, "Hit 0", "Hit 1", "Hit 2"))
        for it in logs.items(day):
            it["category"] = "Power"
        db.x("UPDATE items SET category = 'Power' WHERE day = ?", (day,))
        sim = Sim(db, lib, logs, day_epoch(day, 3600 * 5 + 5))
        sim.run(52)
        assert any("short: added" in e["text"] for e in sim.p.events)
        assert len(logs.items(day)) >= 4
        # seven songs (~66 s) for 45 s: too long even at +4%, so it drops what it must
        day = "2026-12-29"
        load(logs, day, songs(db, "Hit 0", "Hit 1", "Hit 2", "Hit 3", "Hit 4", "Hit 5", "Oldie 0"))
        sim = Sim(db, lib, logs, day_epoch(day, 3600 * 5 + 5))
        sim.run(52)
        assert any("long: dropped" in e["text"] for e in sim.p.events)
        assert sum(1 for i in logs.items(day) if i["state"] == "skipped") >= 1
    finally:
        db.save_settings({"hours": {"on": False}})



def _aired_earlier(db, day, *titles):
    for k, t in enumerate(titles):
        r = db.one("SELECT * FROM songs WHERE title = ?", (t,))
        db.x("INSERT INTO plays (started, song_id, title, artist, category, type) VALUES (?, ?, ?, ?, ?, 'song')",
             (day_epoch(day, 3600 + k * 60), r["id"], r["title"], r["artist"], r["category"]))


def test_short_hour_is_filled_with_songs_not_played_today(station):
    db, lib, logs, sch = station
    db.save_settings({"hours": {"on": True, "start": "00:10", "end": "01:05", "max_stretch_pct": 4, "fade_s": 0.5}})
    try:
        day = "2026-12-30"
        _aired_earlier(db, day, "Hit 2", "Hit 3")              # played at 01:00 today
        rows = songs(db, "Hit 0", "Hit 1")                      # ~19 s of music for a 55 s window
        load(logs, day, rows)
        db.x("UPDATE items SET category = 'Power' WHERE day = ?", (day,))
        sim = Sim(db, lib, logs, day_epoch(day, 3600 * 5 + 5))  # 05:00:05, in the news hole
        sim.run(62)
        fills = [i for i in logs.items(day) if (i.get("data") or {}).get("fill")]
        assert len(fills) >= 3, [i["title"] for i in logs.items(day)]
        titles = [i["title"] for i in fills]
        assert set(titles[:2]) == {"Hit 4", "Hit 5"}             # songs not played today go first;
        assert titles[2:] in ([], ["Hit 2"], ["Hit 2", "Hit 3"])  # then, if the category runs out, the
                                                                  # one aired longest ago (no dead air)
        assert len(set(titles)) == len(titles) and not {"Hit 0", "Hit 1"} & set(titles)
        plays = db.q("SELECT * FROM plays WHERE started >= ? ORDER BY started", (day_epoch(day, 3600 * 5),))
        assert abs(plays[-1]["ended"] - day_epoch(day, 3600 * 5 + 65)) < 0.05      # lands on the end mark
        assert any("short: added" in e["text"] for e in sim.p.events)
    finally:
        db.save_settings({"hours": {"on": False}})


def test_fill_skips_songs_coming_up_later_today(station):
    db, lib, logs, sch = station
    db.save_settings({"hours": {"on": True, "start": "00:10", "end": "00:50", "max_stretch_pct": 4, "fade_s": 0.5}})
    try:
        day = "2026-12-31"
        later = songs(db, "Hit 4", "Hit 5")
        load(logs, day, songs(db, "Hit 0") + [{"type": "song", "song_id": r["id"], "title": r["title"],
                                              "artist": r["artist"], "sched": 3600 * 9} for r in later])
        db.x("UPDATE items SET category = 'Power' WHERE day = ?", (day,))
        sim = Sim(db, lib, logs, day_epoch(day, 3600 * 5 + 5))
        sim.run(48)
        fills = [i["title"] for i in logs.items(day) if (i.get("data") or {}).get("fill")]
        assert fills and not {"Hit 4", "Hit 5"} & set(fills), fills
    finally:
        db.save_settings({"hours": {"on": False}})


def test_fill_off_only_adds_when_scaling_cant_fix_it(station):
    db, lib, logs, sch = station
    # 3 songs need ~28 s and the window is 29 s: within the 4% scaling, so with fill off nothing is added
    db.save_settings({"hours": {"on": True, "start": "00:10", "end": "00:39", "max_stretch_pct": 4,
                                "fade_s": 0.5, "fill": False}})
    try:
        day = "2027-01-01"
        load(logs, day, songs(db, "Hit 0", "Hit 1", "Hit 2"))
        db.x("UPDATE items SET category = 'Power' WHERE day = ?", (day,))
        sim = Sim(db, lib, logs, day_epoch(day, 3600 * 5 + 5))
        sim.run(36)
        fills = [i for i in logs.items(day) if (i.get("data") or {}).get("fill")]
        assert not fills                                        # ~1 s short: slowed down, nothing added
    finally:
        db.save_settings({"hours": {"on": False}})



def test_status_counts_down_through_the_news_hole(station):
    db, lib, logs, sch = station
    db.save_settings({"hours": {"on": True, "start": "00:10", "end": "00:50", "max_stretch_pct": 4, "fade_s": 0.5}})
    try:
        day = "2027-01-02"
        load(logs, day, songs(db, "Hit 0", "Hit 1", "Hit 2", "Hit 3"))
        sim = Sim(db, lib, logs, day_epoch(day, 3600 * 5 + 2))   # 05:00:02, in the hole
        sim.run(1)
        st = sim.p.status()
        assert st["idle"] == "hour" and st["on_air"] is None
        assert st["hole"]["resumes"] == day_epoch(day, 3600 * 5 + 10)
        assert st["hole"]["began"] == day_epoch(day, 3600 * 4 + 50)
        assert abs(st["hole"]["left"] - 7.0) < 0.1
        sim.run(4)
        assert abs(sim.p.status()["hole"]["left"] - 3.0) < 0.1         # counting down
        sim.run(5)
        st = sim.p.status()
        assert "hole" not in st and st["on_air"]["title"] == "Hit 0"   # music on the mark: no countdown
    finally:
        db.save_settings({"hours": {"on": False}})


# ------------------------------------------------------------------ processing and Icecast
def _music_like(secs=12, seed=3):
    rng = np.random.default_rng(seed)
    x = (rng.standard_normal((SR * secs, 2)) * 0.05).astype(np.float32)
    x[SR * 3:SR * 6] *= 6                              # a loud passage
    x[SR * 7:SR * 7 + 100] = 0.99                      # a transient spike
    x[SR * 9:] *= 0.2                                  # a soft passage
    return x


def test_processing_evens_levels_and_never_passes_the_ceiling():
    from onair.processing import Processor
    x = _music_like()
    rms = lambda a: 20 * np.log10(np.sqrt(np.mean(a ** 2)))  # noqa: E731
    spread_in = rms(x[SR * 4:SR * 6]) - rms(x[SR * 10:SR * 12])
    for preset in ("light", "medium", "heavy"):
        p = Processor({"on": True, "preset": preset, "ceiling_db": -1.0, "bass_db": 4})
        sizes = [960, 48, 333, 1920, 7]                # the output hands over odd block sizes too
        out, i, k = [], 0, 0
        while i < len(x):
            n = sizes[k % len(sizes)]
            out.append(p.process(x[i:i + n]))
            i += n
            k += 1
        y = np.concatenate(out)
        assert y.shape == x.shape and np.isfinite(y).all()
        assert np.abs(y).max() <= 10 ** (-1 / 20) + 1e-6, preset            # never over the ceiling
        spread_out = rms(y[SR * 4:SR * 6]) - rms(y[SR * 10:SR * 12])
        assert spread_out < spread_in - 6, (preset, spread_in, spread_out)  # loud and soft brought closer


def test_limiter_is_exact_and_delays_15_ms():
    from onair.processing import Processor
    p = Processor({"on": True, "agc": False, "preset": "light", "highpass_hz": 0, "ceiling_db": -2.0})
    p.makeup, p.threshold = 0.0, 50.0                  # limiter only
    z = np.zeros((SR // 2, 2), np.float32)
    z[5000] = 1.0
    z[9000:9480] = 0.3                                 # below the ceiling: untouched
    y = np.concatenate([p.process(z[i:i + 960]) for i in range(0, len(z), 960)])
    d = p.latency
    assert 0.0149 * SR <= d <= 0.0151 * SR
    assert np.argmax(np.abs(y[:, 0])) == 5000 + d
    assert abs(y[5000 + d, 0] - 10 ** (-2 / 20)) < 1e-4
    assert np.allclose(y[9000 + d + 200:9480 + d - 50, 0], 0.3, atol=1e-4)


class _FakeIcecast:
    """Enough of Icecast for a source client: PUT/SOURCE with basic auth, metadata, status-json."""

    def __init__(self, password="hackme"):
        import socketserver
        import threading as th
        self.password, self.bytes, self.head, self.titles, self.sources, self.refused = password, 0, b"", [], 0, 0
        fake = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                import base64 as b64
                import json as js
                import urllib.parse as up
                line = self.rfile.readline().decode("latin-1").strip()
                if not line:
                    return
                method, path, _ = line.split(" ", 2)
                hdr = {}
                while True:
                    l2 = self.rfile.readline().decode("latin-1").strip()
                    if not l2:
                        break
                    k, _, v = l2.partition(":")
                    hdr[k.strip().lower()] = v.strip()
                auth = hdr.get("authorization", "")
                ok = auth == "Basic " + b64.b64encode(f"source:{fake.password}".encode()).decode()
                if path.startswith("/status-json.xsl"):
                    body = js.dumps({"icestats": {"source": {"listenurl": "http://x:8000/wtic", "listeners": 3}}}).encode()
                    self.wfile.write(b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n" + body)
                    return
                if not ok:
                    fake.refused += 1
                    self.wfile.write(b"HTTP/1.0 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
                    return
                if path.startswith("/admin/metadata"):
                    fake.titles.append(up.parse_qs(up.urlparse(path).query).get("song", [""])[0])
                    self.wfile.write(b"HTTP/1.0 200 OK\r\nContent-Type: text/xml\r\n\r\n<iceresponse><return>1</return></iceresponse>")
                    return
                fake.sources += 1
                self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n" if hdr.get("expect") else b"HTTP/1.0 200 OK\r\n\r\n")
                self.wfile.flush()
                while True:
                    b = self.rfile.read1(65536) if hasattr(self.rfile, "read1") else self.rfile.read(4096)
                    if not b:
                        break
                    if len(fake.head) < 4096:
                        fake.head += b[:4096]
                    fake.bytes += len(b)

        class S(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True
        self.srv = S(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        th.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _pump(ic, secs, x=None):
    """Feed the stream in real time, in 5 ms blocks like the output thread."""
    x = _music_like(int(secs) + 1) if x is None else x
    t0 = time.monotonic()
    for i in range(0, int(secs * SR), 240):
        ic.feed(x[i:i + 240])
        lag = t0 + (i + 240) / SR - time.monotonic()
        if lag > 0:
            time.sleep(lag)


def test_icecast_streams_mp3_with_titles_and_listeners():
    from onair.icecast import IcecastOut
    srv = _FakeIcecast()
    ic = IcecastOut({"on": True, "host": "127.0.0.1", "port": srv.port, "mount": "/wtic", "password": "hackme",
                     "format": "mp3", "bitrate": 128}, "WTIC", now_playing=lambda: "Mariah Carey - All I Want For Christmas Is You",
                    processing={"on": True, "preset": "medium"})
    ic.start()
    try:
        _pump(ic, 5.0)
        st = ic.status()
        assert st["connected"] and not st["error"], st
        assert srv.sources == 1 and srv.bytes > 128000 / 8 * 2          # a couple of seconds of 128 kbps
        assert srv.head[:3] == b"ID3" or (srv.head[0] == 0xFF and srv.head[1] & 0xE0 == 0xE0)   # MP3
        assert srv.titles and srv.titles[-1] == "Mariah Carey - All I Want For Christmas Is You"
        assert st["listeners"] == 3 and st["processing"] is not None
    finally:
        ic.close()
        srv.close()


def test_icecast_explains_a_wrong_password_and_reconnects():
    from onair.icecast import IcecastOut, validate
    srv = _FakeIcecast(password="right")
    ic = IcecastOut({"on": True, "host": "127.0.0.1", "port": srv.port, "mount": "/wtic", "password": "wrong"}, "WTIC")
    ic.start()
    try:
        _pump(ic, 3.0)
        st = ic.status()
        assert not st["connected"] and "password" in (st["error"] or ""), st
        assert srv.refused >= 1 and srv.bytes == 0
    finally:
        ic.close()
        srv.close()
    for bad in ({"on": True, "host": ""}, {"mount": "wtic"}, {"format": "wav"}, {"bitrate": 100},
                {"host": "http://x"}, {"port": 70000}):
        with pytest.raises(ValueError):
            validate({"host": "h", **bad})
    validate({"on": True, "host": "stream.example.com", "port": 8000, "mount": "/wtic", "format": "aac", "bitrate": 64})


def test_icecast_never_holds_up_the_output():
    from onair.icecast import IcecastOut, BUFFER_S
    ic = IcecastOut({"on": True, "host": "127.0.0.1", "port": 9, "mount": "/x"}, "WTIC")   # nothing there; not started
    t0 = time.perf_counter()
    blk = np.zeros((240, 2), np.float32)
    for _ in range(int(8 * SR / 240)):                 # 8 s of audio with no server: must not block or grow
        ic.feed(blk)
    assert time.perf_counter() - t0 < 1.0
    assert ic.buf_frames <= BUFFER_S * SR and ic.dropped >= 2.9 * SR
