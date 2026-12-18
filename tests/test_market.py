"""Offline tests for the mixer/state machine (no ffmpeg, no network): run with pytest."""
import os
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from marketcast.audio import SR, Clip
from marketcast.clock import Schedule, TrafficLog, build_clocks
from marketcast.market import Market
from marketcast.triggers import Cue, TriggerParser, parse_icy_metadata
from marketcast.config import DEFAULT_TRIGGERS


class FakeCache:
    """Every path resolves to a constant-level clip whose value encodes its identity."""

    def __init__(self, levels: dict, secs: float = 1.0):
        self.levels, self.secs = levels, secs

    def get(self, path):
        lvl = self.levels[os.path.basename(os.path.dirname(path))]
        return Clip(path, np.full((int(self.secs * SR), 2), int(lvl * 32767), np.int16))

    def request(self, path):
        pass

    def invalidate(self, path):
        pass


def make_market(tmp_path, slot_duration=None, rejoin=False, expect_rejoin=True, expect_legal_id=False,
                legal_id=None, **mix):
    cats = ("liners", "legal_ids", "spots", "fill") + (("rejoin",) if rejoin else ())
    for cat in cats:
        d = tmp_path / cat
        d.mkdir(exist_ok=True)
        for i in range(2):
            (d / f"{cat}{i}.wav").write_bytes(b"x")
    cfg = {
        "id": "test", "timezone": "UTC",
        "categories": {c: {"path": [str(tmp_path / c)]} for c in cats},
        "clocks": {"std": {"breaks": [{"name": "A", "at": "15:00", "id": "A", "window_s": 600,
                                       "duration_s": slot_duration, "legal_id": legal_id,
                                       "items": [{"category": "spots", "count": 2}]}]}},
        "schedule": {"default": "std"},
        "mix": {"duck_db": -20, "duck_ms": 10, "duck_lead_ms": 0, "fade_ms": 1, "fill_db": 0, **mix},
        "legal_id_failsafe": {"enabled": False},
        "expect_rejoin": expect_rejoin, "expect_legal_id": expect_legal_id,
    }
    cache = FakeCache({"liners": 0.1, "legal_ids": 0.2, "spots": 0.3, "fill": 0.05, "rejoin": 0.4}, secs=1.0)
    m = Market(cfg, cache)
    m.now = datetime(2026, 12, 11, 10, 14, 50, tzinfo=timezone.utc)
    return m


def run(m, seconds, net_level=0.5, block=2400):
    net = np.full((block, 2), net_level, np.float32)
    out = [m.render(net, True) for _ in range(int(seconds * SR / block))]
    return np.concatenate(out)[:, 0]


def level_at(x, t):
    return float(x[int(t * SR)])


def test_network_passthrough(tmp_path):
    m = make_market(tmp_path)
    x = run(m, 0.5)
    assert abs(level_at(x, 0.4) - 0.5) < 1e-4


def test_liner_ducks_network_and_mixes(tmp_path):
    m = make_market(tmp_path)
    m.cue(Cue("liner"))
    x = run(m, 2.0)
    ducked = 0.5 * 10 ** (-20 / 20)
    assert abs(level_at(x, 0.5) - (ducked + 0.1)) < 1e-3   # liner over ducked network
    assert abs(level_at(x, 1.8) - 0.5) < 1e-3              # back to full after the 1 s liner


def test_legal_id_over_network_by_default(tmp_path):
    m = make_market(tmp_path)
    m.cue(Cue("legal_id"))
    x = run(m, 2.0)
    assert abs(level_at(x, 0.5) - (0.5 * 10 ** (-20 / 20) + 0.2)) < 1e-3   # network ducked, ID on top


def test_legal_id_under_network(tmp_path):
    m = make_market(tmp_path, legal_id_mix="under", legal_id_under_db=-6)
    m.cue(Cue("legal_id"))
    x = run(m, 2.0)
    under = 0.2 * 10 ** (-6 / 20)
    assert abs(level_at(x, 0.01) - (0.5 + under)) < 1e-3   # starts at once, no duck lead
    assert abs(level_at(x, 0.5) - (0.5 + under)) < 1e-3    # network at full level, ID beneath at -6 dB
    assert abs(level_at(x, 1.8) - 0.5) < 1e-3              # gone after the 1 s ID
    m.cue(Cue("liner"))                                    # liners still duck as before
    x = run(m, 0.5)
    assert abs(level_at(x, 0.3) - (0.5 * 10 ** (-20 / 20) + 0.1)) < 1e-3


def test_legal_id_under_default_level(tmp_path):
    m = make_market(tmp_path, legal_id_mix="under")
    m.cue(Cue("legal_id"))
    x = run(m, 1.0)
    assert abs(level_at(x, 0.5) - (0.5 + 0.2 * 10 ** (-12 / 20))) < 1e-3


def test_break_mutes_network_plays_spots_then_fill(tmp_path):
    m = make_market(tmp_path)
    m.cue(Cue("break_start", break_id="A", duration=3.0))
    assert m.break_info["slot"] == "A" and m.break_info["source"] == "clock"
    x = run(m, 4.0)
    assert abs(level_at(x, 0.5) - 0.3) < 1e-3   # spot 1, network muted
    assert abs(level_at(x, 1.5) - 0.3) < 1e-3   # spot 2
    assert abs(level_at(x, 2.5) - 0.05) < 1e-3  # spots ran out -> fill
    assert abs(level_at(x, 3.5) - 0.5) < 1e-3   # dur=3 elapsed -> network back
    assert not m.in_break


def test_break_end_cue_cuts(tmp_path):
    m = make_market(tmp_path)
    m.cue(Cue("break_start", break_id="A"))
    run(m, 0.5)
    m.cue(Cue("break_end"))
    x = run(m, 0.5)
    assert abs(level_at(x, 0.4) - 0.5) < 1e-3


def test_finish_policy_waits_for_spot(tmp_path):
    m = make_market(tmp_path, break_end_policy="finish")
    m.cue(Cue("break_start", break_id="A"))
    run(m, 0.5)
    m.cue(Cue("break_end"))
    x = run(m, 1.0)
    assert abs(level_at(x, 0.3) - 0.3) < 1e-3   # spot 1 finishes (ends at 1.0 s)
    assert abs(level_at(x, 0.8) - 0.5) < 1e-3   # spot 2 dropped, network back


def test_liner_ignored_in_break_and_id_inserted(tmp_path):
    m = make_market(tmp_path)
    m.cue(Cue("break_start", break_id="A"))
    m.cue(Cue("liner"))
    assert not m.overlay_queue
    run(m, 0.2)
    m.cue(Cue("legal_id"))
    x = run(m, 2.0)
    assert abs(level_at(x, 1.3) - 0.2) < 1e-3   # ID right after spot 1


def test_unscheduled_break_is_muted_fill(tmp_path):
    m = make_market(tmp_path)
    m.now = datetime(2026, 12, 11, 10, 40, 0, tzinfo=timezone.utc)  # no slot near :40
    m.cue(Cue("break_start"))
    assert m.break_info["slot"] is None
    x = run(m, 0.5)
    assert abs(level_at(x, 0.3) - 0.05) < 1e-3


def test_traffic_log_overrides_clock(tmp_path):
    m = make_market(tmp_path)
    tdir = tmp_path / "traffic"
    tdir.mkdir()
    (tdir / "2026-12-11.csv").write_text("hour,slot,file\n10,A,fill/fill0.wav\n")
    m.traffic = TrafficLog(str(tdir), str(tmp_path))
    m.cue(Cue("break_start", break_id="A", duration=5))
    assert m.break_info["source"] == "traffic"
    assert m.break_info["items"] == ["fill0.wav"]


def test_trigger_parsing():
    p = TriggerParser(DEFAULT_TRIGGERS)
    c = p.parse({"StreamTitle": "BREAK_START dur=120 id=B"})
    assert (c.action, c.duration, c.break_id) == ("break_start", 120.0, "B")
    assert p.parse({"StreamTitle": "BREAK_END"}).action == "break_end"
    assert p.parse({"StreamTitle": "LINER cat=weather"}).category == "weather"
    assert p.parse({"StreamTitle": "Breaking Benjamin - So Cold"}) is None
    f = parse_icy_metadata(b"StreamTitle='It's a cue';StreamUrl='';\0\0")
    assert f["StreamTitle"] == "It's a cue"


def test_schedule_match_crosses_hour():
    clocks = build_clocks({"c": {"breaks": [{"name": "TOH", "at": "58:00", "window_s": 300}]}})
    s = Schedule(clocks, {"default": "c"})
    slot, t = s.match(datetime(2026, 1, 1, 11, 1, 0))
    assert slot.name == "TOH" and t.hour == 10 and t.minute == 58


def test_break_toggle_starts_and_ends(tmp_path):
    m = make_market(tmp_path)
    m.cue(Cue("break_toggle", break_id="A"))
    assert m.in_break
    run(m, 0.5)
    m.cue(Cue("break_toggle"))
    assert not m.in_break


def test_break_toggle_late_end_after_timeout_is_not_a_new_break(tmp_path):
    m = make_market(tmp_path)
    m.cue(Cue("break_toggle", break_id="A", duration=1.0))
    run(m, 1.5)                       # break timed out on its own
    assert not m.in_break
    m.cue(Cue("break_toggle"))        # the network's (late) end pulse
    assert not m.in_break             # ...must not start a new break
    m.cue(Cue("break_toggle", break_id="A"))  # next real break start
    assert m.in_break


def test_no_rejoin_break_length_from_clock_slot(tmp_path):
    m = make_market(tmp_path, slot_duration=2.5, expect_rejoin=False)
    m.cue(Cue("break_start", break_id="A"))
    assert m.break_info["length_from"] == "clock"
    x = run(m, 3.5)
    assert abs(level_at(x, 2.2) - 0.05) < 1e-3   # spots done at 2 s -> fill until 2.5 s
    assert abs(level_at(x, 3.0) - 0.5) < 1e-3    # rejoined at the slot length, no rejoin cue
    assert not m.in_break


def test_cue_duration_beats_slot_and_default(tmp_path):
    m = make_market(tmp_path, slot_duration=90, default_break_s=60)
    m.cue(Cue("break_start", break_id="A", duration=30))
    assert (m.break_info["duration_s"], m.break_info["length_from"]) == (30, "cue")


def test_default_break_length_for_unscheduled_break(tmp_path):
    m = make_market(tmp_path, default_break_s=1.0, expect_rejoin=False)
    m.now = datetime(2026, 12, 11, 10, 40, 0, tzinfo=timezone.utc)   # no clock slot near
    m.cue(Cue("break_start"))
    assert m.break_info["length_from"] == "default"
    run(m, 1.5)
    assert not m.in_break


def test_rejoin_after_spots(tmp_path):
    m = make_market(tmp_path, slot_duration=120, rejoin_after_spots=True)
    m.cue(Cue("break_start", break_id="A"))
    x = run(m, 2.5)
    assert abs(level_at(x, 1.5) - 0.3) < 1e-3   # spot 2
    assert abs(level_at(x, 2.3) - 0.5) < 1e-3   # network back right after the last spot, no fill
    assert not m.in_break


def test_engine_guesses_whether_feed_sends_rejoin():
    from marketcast.engine import Engine
    base = {"engine": {}, "source": {"type": "livewire"}, "triggers": DEFAULT_TRIGGERS}
    start_only = {"host": "x", "map": [{"port": 1, "pin": 1, "when": "closed", "action": "break_start"}]}
    with_end = {"host": "x", "map": start_only["map"] + [{"port": 1, "pin": 2, "action": "break_end"}]}
    assert Engine._feed_sends_rejoin({**base, "gpio": start_only}) is False
    assert Engine._feed_sends_rejoin({**base, "gpio": with_end}) is True
    assert Engine._feed_sends_rejoin({**base, "gpio": start_only, "engine": {"expect_rejoin": True}}) is True


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


# ---------------------------------------------------------------- rejoin cut
def test_rejoin_cue_plays_rejoin_cut_then_network(tmp_path):
    m = make_market(tmp_path, rejoin=True, rejoin_mix="clear")
    m.cue(Cue("break_start", break_id="A"))
    run(m, 0.5)                                  # into spot 1
    m.cue(Cue("break_end"))
    x = run(m, 2.0)
    assert abs(level_at(x, 0.3) - 0.4) < 1e-3   # rejoin cut in the clear (spot cut, network muted)
    assert abs(level_at(x, 1.9) - 0.5) < 1e-2   # then the network returns
    assert not m.in_break


def test_timed_break_ends_with_rejoin_cut(tmp_path):
    m = make_market(tmp_path, slot_duration=1.5, rejoin=True, rejoin_mix="clear", expect_rejoin=False)
    m.cue(Cue("break_start", break_id="A"))
    x = run(m, 4.0)
    assert abs(level_at(x, 1.0) - 0.3) < 1e-3   # spot
    assert abs(level_at(x, 2.0) - 0.4) < 1e-3   # break length reached: rejoin cut
    assert abs(level_at(x, 3.8) - 0.5) < 1e-2   # network back after the 1 s cut
    events = [e["event"] for e in m.recent]
    assert "BREAK_END_PENDING" in events and events[-1] == "BREAK_END"


def test_finish_policy_plays_current_spot_then_rejoin_cut(tmp_path):
    m = make_market(tmp_path, rejoin=True, rejoin_mix="clear", break_end_policy="finish")
    m.cue(Cue("break_start", break_id="A"))
    run(m, 0.3)
    m.cue(Cue("break_end"))
    x = run(m, 3.0)
    assert abs(level_at(x, 0.5) - 0.3) < 1e-3   # current spot finishes
    assert abs(level_at(x, 1.2) - 0.4) < 1e-3   # then the rejoin cut (second spot dropped)
    assert abs(level_at(x, 2.8) - 0.5) < 1e-2   # then network


def test_no_rejoin_audio_means_straight_back(tmp_path):
    m = make_market(tmp_path)                   # no rejoin category at all
    m.cue(Cue("break_start", break_id="A"))
    run(m, 0.5)
    m.cue(Cue("break_end"))
    x = run(m, 0.5)
    assert not m.in_break and abs(level_at(x, 0.4) - 0.5) < 1e-2


# Default: the rejoin cut plays over the network's own rejoin audio.
NET, CUT = 0.5, 0.4


def test_rejoin_cut_plays_over_returning_network(tmp_path):
    m = make_market(tmp_path, rejoin=True)       # rejoin_mix defaults to "over"
    m.cue(Cue("break_start", break_id="A"))
    run(m, 0.5)
    m.cue(Cue("break_end"))
    x = run(m, 2.0)
    assert not m.in_break                        # the network is back at once...
    duck = 10 ** (-20 / 20)                    # the helper's duck_db: rejoin cuts duck like liners
    assert abs(level_at(x, 0.5) - (NET * duck + CUT)) < 1e-2   # ...ducked, with the cut over it
    assert abs(level_at(x, 1.8) - NET) < 1e-2    # cut over: network at full level
    assert [e for e in m.recent if e["event"] == "PLAY"][-1]["kind"] == "rejoin"


def test_rejoin_cut_over_network_own_duck_level(tmp_path):
    m = make_market(tmp_path, slot_duration=1.0, rejoin=True, rejoin_duck_db=-6, expect_rejoin=False)
    m.cue(Cue("break_start", break_id="A"))
    x = run(m, 3.5)                              # timed break: ends after 1 s on its own
    assert abs(level_at(x, 1.6) - (NET * 10 ** (-6 / 20) + CUT)) < 1e-2
    assert abs(level_at(x, 3.3) - NET) < 1e-2


def test_rejoin_cut_over_network_after_finishing_spot(tmp_path):
    m = make_market(tmp_path, rejoin=True, break_end_policy="finish")
    m.cue(Cue("break_start", break_id="A"))
    run(m, 0.3)
    m.cue(Cue("break_end"))
    x = run(m, 3.0)
    assert abs(level_at(x, 0.5) - 0.3) < 1e-3   # current spot finishes in the clear
    assert abs(level_at(x, 1.3) - (NET * 10 ** (-20 / 20) + CUT)) < 1e-2   # then network + cut
    assert abs(level_at(x, 2.8) - NET) < 1e-2



# ---------------------------------------------------------------- each trigger does only its own job
def test_feed_with_rejoins_ends_breaks_on_the_rejoin_not_the_clock(tmp_path):
    m = make_market(tmp_path, slot_duration=1.0, default_break_s=1.0)      # feed sends rejoins
    m.cue(Cue("break_start", break_id="A"))
    assert m.break_info["length_from"] == "rejoin cue" and m.break_info["duration_s"] is None
    x = run(m, 3.0)
    assert m.in_break and abs(level_at(x, 2.5) - 0.05) < 1e-3   # still in the break, on fill
    m.cue(Cue("break_end"))
    x = run(m, 0.5)
    assert not m.in_break and abs(level_at(x, 0.4) - 0.5) < 1e-3


def test_top_of_hour_rejoin_then_legal_id_is_not_another_break(tmp_path):
    """The network ends its TOH break, then fires the legal ID at 59:50: the ID plays over the
    network and no second local break starts."""
    m = make_market(tmp_path, expect_legal_id=True, legal_id="end")
    m.now = datetime(2026, 12, 11, 10, 58, 0, tzinfo=timezone.utc)
    m.cue(Cue("break_start"))
    run(m, 2.5)
    m.cue(Cue("break_end"))
    run(m, 0.3)
    assert not m.in_break
    m.cue(Cue("legal_id"), datetime(2026, 12, 11, 10, 59, 50, tzinfo=timezone.utc))
    x = run(m, 1.5)
    assert not m.in_break
    ducked = 0.5 * 10 ** (-20 / 20)
    assert abs(level_at(x, 0.5) - (ducked + 0.2)) < 1e-3     # ID over the ducked network
    assert abs(level_at(x, 1.4) - 0.5) < 1e-3                # then straight back to content
    assert [e["event"] for e in m.recent].count("BREAK_START") == 1


def test_clock_legal_id_skipped_when_the_feed_has_its_own_id_trigger(tmp_path):
    m = make_market(tmp_path, legal_id="end", expect_legal_id=True)
    m.cue(Cue("break_start", break_id="A"))
    assert m.break_info["items"] == ["spots0.wav", "spots1.wav"] and m.break_info["legal_id"] == "own trigger"
    (tmp_path / "x").mkdir()
    m2 = make_market(tmp_path / "x", legal_id="end")
    m2.cue(Cue("break_start", break_id="A"))
    assert m2.break_info["items"][-1].startswith("legal_ids")       # no ID trigger: the clock adds it


def test_toggle_end_pulse_long_after_a_timed_out_break_is_still_its_end(tmp_path):
    m = make_market(tmp_path, max_break_s=600)
    m.cue(Cue("break_toggle", break_id="A", duration=1.0))
    run(m, 1.5)
    assert not m.in_break
    m.cue(Cue("break_toggle"), m.now + timedelta(seconds=150))
    assert not m.in_break                                  # 2.5 min later: still that break's end


def test_id_and_rejoin_messages_win_over_a_broad_break_rule():
    from marketcast.triggers import TriggerParser
    p = TriggerParser([{"match": "^BREAK", "action": "break_start"},
                       {"match": "ID$", "action": "legal_id"},
                       {"match": "END$", "action": "break_end"}])
    assert p.parse({"StreamTitle": "BREAK ID"}).action == "legal_id"
    assert p.parse({"StreamTitle": "BREAK END"}).action == "break_end"
    assert p.parse({"StreamTitle": "BREAK 60"}).action == "break_start"
    d = TriggerParser(DEFAULT_TRIGGERS)
    for text, action in [("BREAK END", "break_end"), ("BREAK-END", "break_end"), ("BREAK ID", "legal_id"),
                         ("STATION ID", "legal_id"), ("BREAK", "break_start"), ("BREAK dur=60", "break_start"),
                         ("BREAK_START id=A", "break_start"), ("REJOIN", "break_end")]:
        assert d.parse({"StreamTitle": text}).action == action, text


def test_udp_id_message_is_not_read_as_a_break():
    from marketcast.udpcues import UdpCues
    got = []
    u = UdpCues({"port": 5999, "map": [{"match": "^BREAK", "action": "break_start"},
                                       {"match": "LEGAL ?ID", "action": "legal_id"}]}, got.append)
    u.handle(b"BREAK LEGAL ID", "127.0.0.1")
    assert [c.action for c in got] == ["legal_id"]


def test_engine_knows_when_the_feed_fires_its_own_legal_ids():
    from marketcast.engine import Engine
    base = {"engine": {}, "source": {"type": "livewire"}, "triggers": DEFAULT_TRIGGERS}
    no_id = {"host": "x", "map": [{"port": 1, "pin": 1, "action": "break_start"}]}
    with_id = {"host": "x", "map": no_id["map"] + [{"port": 1, "pin": 3, "action": "legal_id"}]}
    assert Engine._feed_sends_legal_id({**base, "gpio": no_id}) is False
    assert Engine._feed_sends_legal_id({**base, "gpio": with_id}) is True
    assert Engine._feed_sends_legal_id({**base, "gpio": with_id, "engine": {"legal_id_from_trigger": False}}) is False


# ------------------------------------------------------------ take / skip local breaks
def test_skipped_break_stays_on_the_network(tmp_path):
    m = make_market(tmp_path)
    m.cue(Cue("breaks_skip", raw="by qa"))
    pos = m.categories["spots"].position
    m.cue(Cue("break_start", break_id="A"))
    x = run(m, 1.0)
    assert not m.in_break
    assert abs(level_at(x, 0.5) - 0.5) < 1e-4            # network at full level, no silence, no spots
    assert m.categories["spots"].position == pos          # rotation not advanced by the skipped break
    st = m.status()
    assert st["take_breaks"] is False and st["skipped_break"]["slot"] == "A"
    m.cue(Cue("break_end"))
    assert m.status()["skipped_break"] is None
    events = [r["event"] for r in m.recent]
    assert "BREAKS_SKIP" in events and "BREAK_SKIPPED" in events and "SKIPPED_END" in events


def test_skipped_break_still_plays_the_clock_legal_id(tmp_path):
    m = make_market(tmp_path, legal_id="start")
    m.cue(Cue("breaks_skip"))
    m.cue(Cue("break_start", break_id="A"))
    x = run(m, 1.5)
    assert not m.in_break
    assert abs(level_at(x, 0.5) - (0.5 * 10 ** (-20 / 20) + 0.2)) < 1e-3   # ID over the ducked network
    assert m.last_legal_id is not None


def test_skip_with_toggle_relay_pairs_the_pulses(tmp_path):
    m = make_market(tmp_path)
    m.cue(Cue("breaks_skip"))
    m.cue(Cue("break_toggle"))                       # start of the network's break: skipped
    assert m.skipped and not m.in_break
    m.now += timedelta(seconds=120)
    m.cue(Cue("break_toggle"))                       # its end
    assert m.skipped is None and not m.in_break
    m.cue(Cue("breaks_take"))
    m.cue(Cue("break_toggle"))                       # next break: taken again
    assert m.in_break


def test_switching_to_skip_mid_break_rejoins_the_network(tmp_path):
    m = make_market(tmp_path)
    m.cue(Cue("break_start", break_id="A"))
    run(m, 0.5)
    assert m.in_break
    m.cue(Cue("breaks_skip"))
    x = run(m, 0.5)
    assert not m.in_break
    assert abs(level_at(x, 0.45) - 0.5) < 1e-2
    m.cue(Cue("break_end"))                          # the network's own rejoin later: nothing to do
    assert not m.in_break


def test_skip_setting_survives_a_restart(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    m = make_market(tmp_path)
    m.state_path = str(state / "test.json")
    m.cue(Cue("breaks_skip"))
    cfg, cache = m.cfg, m.cache
    m2 = Market(cfg, cache, state_dir=str(state))
    assert m2.take_breaks is False
    m2.cue(Cue("breaks_take"))
    assert Market(cfg, cache, state_dir=str(state)).take_breaks is True


def test_breaks_actions_are_not_trigger_actions():
    from marketcast.triggers import ACTIONS
    assert "breaks_skip" not in ACTIONS and "breaks_take" not in ACTIONS


def test_skipped_break_plays_the_rejoin_cut_at_the_network_rejoin(tmp_path):
    m = make_market(tmp_path, rejoin=True, rejoin_duck_db=-20)
    m.cue(Cue("breaks_skip"))
    m.cue(Cue("break_start", break_id="A"))
    x = run(m, 0.5)
    assert abs(level_at(x, 0.4) - 0.5) < 1e-4                 # network on the air during the break
    m.cue(Cue("break_end"))
    x = run(m, 1.5)
    assert abs(level_at(x, 0.5) - (0.5 * 10 ** (-20 / 20) + 0.4)) < 1e-3   # rejoin cut over the ducked network
    assert abs(level_at(x, 1.4) - 0.5) < 1e-2
    assert any(r["event"] == "SKIPPED_END" and "rejoin cut" in r["detail"] for r in m.recent)


def test_skipped_break_with_rejoin_mix_clear_keeps_the_network_on(tmp_path):
    m = make_market(tmp_path, rejoin=True, rejoin_mix="clear", rejoin_duck_db=-20)
    m.cue(Cue("breaks_skip"))
    m.cue(Cue("break_start", break_id="A"))
    m.cue(Cue("break_end"))
    x = run(m, 1.5)
    assert abs(level_at(x, 0.5) - (0.5 * 10 ** (-20 / 20) + 0.4)) < 1e-3   # over the network, never muted


def test_skipped_break_end_id_then_rejoin_cut(tmp_path):
    m = make_market(tmp_path, rejoin=True, legal_id="end", rejoin_duck_db=-20)
    m.cue(Cue("breaks_skip"))
    m.cue(Cue("break_start", break_id="A"))
    x = run(m, 0.5)
    assert abs(level_at(x, 0.4) - 0.5) < 1e-4                 # no ID at the start: it belongs at the end
    m.cue(Cue("break_end"))
    x = run(m, 2.5)
    duck = 0.5 * 10 ** (-20 / 20)
    assert abs(level_at(x, 0.5) - (duck + 0.2)) < 1e-3       # legal ID first
    assert abs(level_at(x, 1.5) - (duck + 0.4)) < 1e-3       # then the rejoin cut


def test_skipped_break_on_a_feed_without_rejoins_ends_at_its_length(tmp_path):
    m = make_market(tmp_path, slot_duration=60, rejoin=True, expect_rejoin=False)
    m.cue(Cue("breaks_skip"))
    m.cue(Cue("break_start", break_id="A"))
    assert m.skipped["length_s"] == 60
    m.tick(m.now + timedelta(seconds=30))
    assert m.skipped
    m.tick(m.now + timedelta(seconds=31))
    assert m.skipped is None
    assert m.overlay_queue and m.overlay_queue[0][1] == "rejoin"


def test_own_trigger_legal_id_plays_while_skipping(tmp_path):
    m = make_market(tmp_path, expect_legal_id=True, legal_id="start")
    m.cue(Cue("breaks_skip"))
    m.cue(Cue("break_start", break_id="A"))
    assert not m.overlay_queue                                # clock ID not added: the feed sends its own
    m.cue(Cue("legal_id"))
    x = run(m, 1.0)
    assert abs(level_at(x, 0.5) - (0.5 * 10 ** (-20 / 20) + 0.2)) < 1e-3
