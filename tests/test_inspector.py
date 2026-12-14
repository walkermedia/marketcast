"""Icecast inspector: the metadata log, and testing patterns against it."""
import json

from marketcast.config import DEFAULT_TRIGGERS
from marketcast.source import PcmBuffer, make_source
from marketcast.triggers import TriggerParser

from test_api import req, server  # noqa: F401  (pytest fixture)


def block(title: str) -> bytes:
    b = f"StreamTitle='{title}';".encode()
    return b + bytes(-len(b) % 16)


def icecast_source(rules=DEFAULT_TRIGGERS):
    return make_source({"type": "icecast", "urls": ["http://127.0.0.1:1/x"]}, TriggerParser(rules), PcmBuffer(1, 2), 0)


def test_log_records_every_change_and_what_it_cued():
    src = icecast_source()
    assert src._on_metadata(block("LEGAL_ID"), first_meta=True) is None   # showing at connect: not fired
    assert src._on_metadata(block("Artist - Song"), first_meta=False) is None
    cue = src._on_metadata(block("LEGAL_ID"), first_meta=False)
    assert cue.action == "legal_id" and cue.rule == 2
    assert src._on_metadata(block("LEGAL_ID"), first_meta=False) is None   # same again: no new cue
    src._on_metadata(block("LEGAL_ID"), first_meta=False)
    log = list(src.meta_log)
    assert [e["fields"]["StreamTitle"] for e in log] == ["LEGAL_ID", "Artist - Song", "LEGAL_ID"]
    assert log[0]["cue"]["action"] == "legal_id" and not log[0]["fired"] and "not fired" in log[0]["note"]
    assert log[1]["cue"] is None
    assert log[2]["fired"] and log[2]["repeats"] == 2
    assert src.meta_blocks == 5


def test_unreadable_metadata_is_shown_raw():
    src = icecast_source()
    src._on_metadata(b"garbage without fields" + bytes(10), first_meta=False)
    assert src.meta_log[-1] == {**src.meta_log[-1], "event": "unparsed", "text": "garbage without fields"}


def test_pattern_tester(server):  # noqa: F811
    base, _, _ = server
    rules = [{"match": "TOH ID", "action": "legal_id"}, {"match": r"^BREAK (?P<break_id>\w)", "action": "break_start"}]
    body = json.dumps({"rules": rules, "samples": [{"StreamTitle": "ChannelQ TOH ID KXYZ"},
                                                   {"StreamTitle": "BREAK B dur=90"}, "Artist - Song"]}).encode()
    code, out, _ = req(f"{base}/api/triggers/test", body, {"Content-Type": "application/json"}, method="POST")
    res = json.loads(out)["results"]
    assert code == 200
    assert res[0]["action"] == "legal_id" and res[0]["rule"] == 0
    assert res[1] == {"action": "break_start", "rule": 1, "break_id": "B", "duration": 90.0, "category": None}
    assert res[2] is None
    bad = json.dumps({"rules": [{"match": "(", "action": "liner"}], "samples": ["x"]}).encode()
    code, out, _ = req(f"{base}/api/triggers/test", bad, {"Content-Type": "application/json"}, method="POST")
    assert code == 200 and "error" in json.loads(out)


def test_inspector_endpoint(server):  # noqa: F811
    base, _, eng = server
    eng.source = icecast_source()
    eng.source._on_metadata(block("LEGAL_ID"), first_meta=False)
    eng.source.stream_info = {"url": "http://user:secret@origin/cq", "metaint": 8192, "name": "ChannelQ"}
    code, out, _ = req(f"{base}/api/inspector")
    d = json.loads(out)
    assert code == 200 and d["entries"][0]["cue"]["action"] == "legal_id"
    assert "secret" not in json.dumps(d)
