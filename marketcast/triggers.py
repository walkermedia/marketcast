"""Turns stream metadata (e.g. ICY StreamTitle) into automation cues."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

log = logging.getLogger(__name__)

ACTIONS = {"break_start", "break_end", "break_toggle", "liner", "legal_id"}

# When one message matches more than one rule, these win over the rest, in this order: a
# legal ID or a rejoin must never be read as the start of a break just because the same
# text also matches a broader break rule (e.g. "BREAK ID" against '^BREAK').
_PRIORITY = {"legal_id": 0, "break_end": 1}


def pick(matches: list):
    """From (action, ...) matches in rule order: the first legal ID, else the first rejoin,
    else simply the first match."""
    if not matches:
        return None
    return min(enumerate(matches), key=lambda im: (_PRIORITY.get(im[1][0], 9), im[0]))[1]


@dataclass
class Cue:
    action: str
    break_id: str | None = None
    duration: float | None = None  # seconds
    category: str | None = None  # e.g. liner category override
    raw: str = ""
    source: str = "metadata"
    rule: int | None = None  # which trigger rule matched (0-based), for the inspector


class TriggerParser:
    """Ordered list of regex rules; first match wins.

    Named groups `break_id`, `duration` (seconds) and `category` are picked up
    from the match when present.
    """

    def __init__(self, rules: list[dict]):
        self.rules = []
        for r in rules:
            action = r["action"]
            if action not in ACTIONS:
                raise ValueError(f"unknown trigger action {action!r}; expected one of {sorted(ACTIONS)}")
            flags = re.IGNORECASE if r.get("ignore_case", True) else 0
            self.rules.append((re.compile(r["match"], flags), action, r.get("field", "StreamTitle")))

    def parse(self, fields: dict[str, str]) -> Cue | None:
        matches = []
        for i, (rx, action, field) in enumerate(self.rules):
            text = fields.get(field)
            if not text:
                continue
            m = rx.search(text)
            if m:
                matches.append((action, i, m, text))
        best = pick(matches)
        if best:
            action, i, m, text = best
            g = m.groupdict()
            # Also accept key=value tokens anywhere in the text, in any order.
            kv = {k.lower(): v for k, v in _KV_RX.findall(text)}
            dur = g.get("duration") or kv.get("dur") or kv.get("duration")
            try:
                duration = float(dur) if dur else None
            except ValueError:
                duration = None
            return Cue(
                action=action,
                break_id=g.get("break_id") or kv.get("id") or None,
                duration=duration,
                category=g.get("category") or kv.get("cat") or kv.get("category") or None,
                raw=text,
                rule=i,
            )
        return None


_KV_RX = re.compile(r"\b(\w+)=([^\s;,'\"]+)")
_FIELD_RX =re.compile(r"(\w+)='(.*?)';(?=\s*\w+='|\s*$)", re.DOTALL)


def decode_icy(block: bytes) -> str:
    raw = block.rstrip(b"\0")
    try:
        return raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return raw.decode("latin-1").strip()


def parse_icy_metadata(block: bytes) -> dict[str, str]:
    return {k: v for k, v in _FIELD_RX.findall(decode_icy(block))}


def cue_summary(cue: Cue | None) -> dict | None:
    if cue is None:
        return None
    return {"action": cue.action, "rule": cue.rule, "break_id": cue.break_id,
            "duration": cue.duration, "category": cue.category}
