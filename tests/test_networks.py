"""Several radio networks in one installation."""
import copy

import pytest
import yaml

from marketcast.config import build_networks
from marketcast.configstore import ConfigStore
from marketcast.station import Station
from marketcast.triggers import Cue


def two_networks(tmp_path):
    return {
        "media_root": str(tmp_path / "media"), "data_dir": str(tmp_path / "data"), "output_dir": str(tmp_path / "hls"),
        "http": {"port": 18099},
        "market_defaults": {"timezone": "America/Chicago"},
        "networks": [
            {"id": "channelq", "name": "ChannelQ", "source": {"urls": ["http://127.0.0.1:1/cq"]},
             "markets": ["wsmw-hd2", "kabc-hd3"]},
            {"id": "talk", "name": "Talk", "source": {"urls": ["http://127.0.0.1:1/talk"]},
             "market_defaults": {"timezone": "America/New_York"}, "mix": {},
             "markets": [{"id": "wsmw-hd4"}]},
        ],
    }


def test_single_network_file_is_one_network_called_main(tmp_path):
    cfgs = build_networks({"media_root": str(tmp_path), "markets": ["k1", "k2"]}, str(tmp_path))
    assert len(cfgs) == 1 and cfgs[0]["_network"]["id"] == "main"
    assert [m["id"] for m in cfgs[0]["markets"]] == ["k1", "k2"]


def test_networks_inherit_top_level_and_share_media(tmp_path):
    cq, talk = build_networks(two_networks(tmp_path), str(tmp_path))
    assert cq["_network"] == {"id": "channelq", "name": "ChannelQ"}
    assert [m["id"] for m in cq["markets"]] == ["wsmw-hd2", "kabc-hd3"]
    assert cq["markets"][0]["timezone"] == "America/Chicago"         # inherited
    assert talk["markets"][0]["timezone"] == "America/New_York"      # the network's own wins
    assert cq["source"]["urls"] != talk["source"]["urls"]
    assert cq["media_root"] == talk["media_root"] and cq["http"] == talk["http"]
    assert cq["markets"][0]["categories"]["liners"]["path"][0].endswith("wsmw-hd2/liners")


@pytest.mark.parametrize("bad, msg", [
    ({"networks": [{"id": "a", "markets": ["x"]}, {"id": "b", "markets": ["x"]}]}, "must be unique"),
    ({"networks": [{"id": "a", "markets": ["x"]}, {"id": "a", "markets": ["y"]}]}, "duplicate network id"),
    ({"networks": [{"id": "has space", "markets": ["x"]}]}, "needs an id"),
    ({"networks": [{"id": "a", "hls": {}, "markets": ["x"]}]}, "shared by every network"),
    ({"networks": []}, "at least one"),
])
def test_network_config_errors(tmp_path, bad, msg):
    with pytest.raises(ValueError, match=msg):
        build_networks(bad, str(tmp_path))


def store_for(tmp_path, user):
    p = tmp_path / "station.yaml"
    p.write_text(yaml.safe_dump(user), encoding="utf-8")
    return ConfigStore(str(p))


def test_validate_flags_udp_port_clash_by_network(tmp_path):
    u = two_networks(tmp_path)
    u["networks"][0]["udp"] = {"port": 5005}
    u["networks"][1]["udp"] = {"port": 5005}
    res = store_for(tmp_path, u).validate(u, u)
    assert not res["ok"]
    assert any(e.startswith("Talk: UDP cue port 5005 is already used by ChannelQ") for e in res["errors"])


def test_restart_needed_is_per_network(tmp_path):
    cur = two_networks(tmp_path)
    store = store_for(tmp_path, cur)

    live = copy.deepcopy(cur)
    live["networks"][1]["market_defaults"]["mix"] = {"legal_id_mix": "under"}
    res = store.validate(live, cur)
    assert res["ok"] and res["restart_needed"] == []
    assert [c["_network"]["id"] for c in res["cfg"]] == ["channelq", "talk"]

    feed = copy.deepcopy(cur)
    feed["networks"][1]["source"] = {"urls": ["http://127.0.0.1:1/other"]}
    assert store.validate(feed, cur)["restart_needed"] == ["Talk: source"]

    added = copy.deepcopy(cur)
    added["networks"].append({"id": "sports", "source": {"urls": ["http://127.0.0.1:1/s"]}, "markets": []})
    res = store.validate(added, cur)
    assert res["ok"] and res["restart_needed"] == ["networks (added/removed)"]

    market = copy.deepcopy(cur)
    market["networks"][0]["markets"].append("kxyz-hd2")
    assert store.validate(market, cur)["restart_needed"] == ["ChannelQ: markets (added/removed)"]


def test_station_routes_cues_and_reports_every_network(tmp_path):
    st = Station(build_networks(two_networks(tmp_path), str(tmp_path)))
    try:
        cq, talk = st.engines
        assert cq.cache is talk.cache                      # one decoded-audio cache
        st.inject(Cue("liner"), ["wsmw-hd4", "kabc-hd3"])  # markets on different networks
        assert cq._inject.get_nowait()[1] == ["kabc-hd3"]
        assert talk._inject.get_nowait()[1] == ["wsmw-hd4"]
        st.inject(Cue("legal_id"), network="talk")
        assert talk._inject.get_nowait()[1] is None and cq._inject.empty()
        with pytest.raises(KeyError):
            st.inject(Cue("liner"), ["nope"])
        s = st.status()
        assert s["multi"] and s["markets"] == 3
        assert [n["network"] for n in s["networks"]] == ["channelq", "talk"]
        assert {m["id"]: m["network"] for m in s["market_status"]} == \
            {"wsmw-hd2": "channelq", "kabc-hd3": "channelq", "wsmw-hd4": "talk"}
        ok, problems = st.healthy()
        assert not ok and any(p.startswith("Talk: ") for p in problems)   # feeds aren't running in a test
    finally:
        for e in st.engines:
            e.shutdown()
