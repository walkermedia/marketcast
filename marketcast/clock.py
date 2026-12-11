"""Program clocks, day/hour schedules and per-day traffic logs."""
from __future__ import annotations

import csv
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta

log = logging.getLogger(__name__)

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_ALIASES = {
    "weekdays": DAYS[:5],
    "weekends": DAYS[5:],
    "daily": DAYS,
    "all": DAYS,
}


def parse_mmss(value) -> int:
    """'15:00' / '15' / 15 -> seconds into the hour."""
    if isinstance(value, (int, float)):
        # A bare 45:00 in YAML 1.1 arrives as the base-60 number 2700; no clock minute is >= 60.
        return int(value) if value >= 60 else int(value * 60)
    parts = str(value).strip().split(":")
    if len(parts) == 1:
        return int(parts[0]) * 60
    return int(parts[0]) * 60 + int(parts[1])


def parse_days(spec) -> set[int]:
    if spec is None:
        return set(range(7))
    items = [spec] if isinstance(spec, str) else list(spec)
    out: set[int] = set()
    for item in items:
        key = str(item).strip().lower()[:8]
        if key in DAY_ALIASES:
            out.update(DAYS.index(d) for d in DAY_ALIASES[key])
        else:
            out.add(DAYS.index(key[:3]))
    return out


def parse_hours(spec) -> set[int]:
    if spec is None:
        return set(range(24))
    items = [spec] if isinstance(spec, (str, int)) else list(spec)
    out: set[int] = set()
    for item in items:
        s = str(item).strip()
        if "-" in s:
            a, b = (int(x) for x in s.split("-", 1))
            out.update(range(a, b + 1))
        else:
            out.add(int(s))
    return out


@dataclass
class Slot:
    name: str
    offset_s: int
    window_s: int = 300
    break_id: str | None = None
    items: list[tuple[str, int]] = field(default_factory=list)  # (category, count)
    legal_id: str | None = None  # None | "start" | "end"
    max_duration_s: float | None = None


@dataclass
class Clock:
    name: str
    slots: list[Slot]


def build_clocks(cfg: dict) -> dict[str, Clock]:
    clocks = {}
    for name, c in (cfg or {}).items():
        slots = []
        for i, b in enumerate(c.get("breaks") or []):
            if b.get("at") in (None, ""):
                raise ValueError(f"clock {name}: break {b.get('name') or i + 1} has no time ('at')")
            items = []
            for it in b.get("items", []):
                if isinstance(it, str):
                    items.append((it, 1))
                else:
                    items.append((it["category"], int(it.get("count", 1))))
            lid = b.get("legal_id")
            if lid is True:
                lid = "start"
            slots.append(Slot(
                name=str(b.get("name", f"break{i + 1}")),
                offset_s=parse_mmss(b["at"]),
                window_s=int(b.get("window_s", c.get("window_s", 300))),
                break_id=str(b["id"]) if b.get("id") is not None else None,
                items=items,
                legal_id=lid or None,
                max_duration_s=b.get("duration_s", b.get("max_duration_s")),  # expected break length
            ))
        clocks[name] = Clock(name, slots)
    return clocks


class Schedule:
    """Chooses a clock for any local hour. Rules are checked in order; first match wins."""

    def __init__(self, clocks: dict[str, Clock], cfg: dict):
        self.clocks = clocks
        self.default = (cfg or {}).get("default")
        self.rules = []
        for r in (cfg or {}).get("rules", []):
            self.rules.append((parse_days(r.get("days")), parse_hours(r.get("hours")), r["clock"]))
        for name in [self.default] + [r[2] for r in self.rules]:
            if name and name not in clocks:
                raise ValueError(f"schedule references unknown clock {name!r}")

    def clock_for(self, dt: datetime) -> Clock | None:
        for days, hours, name in self.rules:
            if dt.weekday() in days and dt.hour in hours:
                return self.clocks[name]
        return self.clocks.get(self.default) if self.default else None

    def slots_around(self, dt: datetime, hours=(-1, 0, 1)):
        base = dt.replace(minute=0, second=0, microsecond=0)
        for h in hours:
            hour_start = base + timedelta(hours=h)
            clock = self.clock_for(hour_start)
            if not clock:
                continue
            for slot in clock.slots:
                yield slot, hour_start + timedelta(seconds=slot.offset_s)

    def match(self, dt: datetime, break_id: str | None = None):
        """Find the clock slot a network break at local time `dt` belongs to."""
        cands = list(self.slots_around(dt))
        if break_id:
            by_id = [(s, t) for s, t in cands if s.break_id and s.break_id.lower() == break_id.lower()
                     and abs((t - dt).total_seconds()) <= 1800]
            if by_id:
                return min(by_id, key=lambda st: abs((st[1] - dt).total_seconds()))
        near = [(s, t) for s, t in cands if abs((t - dt).total_seconds()) <= s.window_s]
        if near:
            return min(near, key=lambda st: abs((st[1] - dt).total_seconds()))
        return None

    def upcoming(self, dt: datetime, lookahead_s: float):
        return [(s, t) for s, t in self.slots_around(dt, hours=(0, 1))
                if 0 <= (t - dt).total_seconds() <= lookahead_s]


class TrafficLog:
    """Daily spot logs exported from traffic: <dir>/YYYY-MM-DD.csv

    Columns: hour,slot,file   (header row optional, '#' lines ignored)
      hour = 0-23 local hour of the clock the slot belongs to
      slot = the slot `name` from the program clock
      file = audio path, absolute or relative to `media_dir`
    Rows are played in file order. A slot listed with file '-' is an
    intentionally empty break (network muted, fill plays).
    """

    def __init__(self, directory: str, media_dir: str):
        self.dir = directory
        self.media_dir = media_dir
        self._cache: dict[str, tuple[float, dict]] = {}

    def items_for(self, slot_time: datetime, slot_name: str) -> list[str] | None:
        hour_start = slot_time.replace(minute=0, second=0, microsecond=0)
        path = os.path.join(self.dir, f"{hour_start:%Y-%m-%d}.csv")
        try:
            mtime = os.stat(path).st_mtime
        except FileNotFoundError:
            return None
        cached = self._cache.get(path)
        if not cached or cached[0] != mtime:
            cached = (mtime, self._parse(path))
            self._cache[path] = cached
            if len(self._cache) > 4:
                self._cache.pop(next(iter(self._cache)))
        return cached[1].get((hour_start.hour, slot_name.lower()))

    def _parse(self, path: str) -> dict:
        rows: dict[tuple[int, str], list[str]] = {}
        with open(path, newline="", encoding="utf-8-sig") as f:
            for row in csv.reader(f):
                if not row or not row[0].strip() or row[0].strip().startswith("#"):
                    continue
                if row[0].strip().lower() == "hour":
                    continue
                try:
                    hour, slot, file = int(row[0]), row[1].strip().lower(), row[2].strip()
                except (ValueError, IndexError):
                    log.warning("traffic %s: bad row %r", path, row)
                    continue
                lst = rows.setdefault((hour, slot), [])
                if file and file != "-":
                    lst.append(file if os.path.isabs(file) else os.path.join(self.media_dir, file))
        log.info("traffic log loaded: %s (%d breaks)", path, len(rows))
        return rows
