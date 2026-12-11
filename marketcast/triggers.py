"""Turns stream metadata (e.g. ICY StreamTitle) into automation cues."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

log = logging.getLogger(__name__)

ACTIONS = {"break_start", "break_end", "break_toggle", "liner", "legal_id"}


@dataclass
class Cue:
    action: str
    break_id: str | None = None
    duration: float | None = None  # seconds
    category: str | None = None  # e.g. liner category override
    raw: str = ""
    source: str = "metadata"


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
        for rx, action, field in self.rules:
            text = fields.get(field)
            if not text:
                continue
            m = rx.search(text)
            if not m:
                continue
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
            )
        return None


_KV_RX = re.compile(r"\b(\w+)=([^\s;,'\"]+)")
_FIELD_RX =re.compile(r"(\w+)='(.*?)';(?=\s*\w+='|\s*$)", re.DOTALL)


def parse_icy_metadata(block: bytes) -> dict[str, str]:
    raw = block.rstrip(b"\0")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    return {k: v for k, v in _FIELD_RX.findall(text.strip())}
