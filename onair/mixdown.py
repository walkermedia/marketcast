"""Hour mixdown: turn a music log or a rotation into finished, exactly timed hour files.

The same idea as onair's hour format, rendered to disk instead of played live:
each hour's music starts at the start mark (default :06:00, after the news hole) and
ends exactly on the end mark (default :59:50, for the legal ID). The file holds just
that stretch: 53:50 of audio, ready to drop into any automation system.

  python -m onair.mixdown --music "I:/WTIC/onair/music/Christmas" \\
      --log "I:/WTIC/onair/logs/WTIC-20261216.csv" --out "I:/Christmas 24x7" --name "Christmas 24x7"

Or build the hours from a rotation (--rotation: Cart, Artist, Title, Category, Weight) and
every song, title and artist is spaced evenly across the set by its weight; see
RotationPlanner. --music may be given more than once.

How an hour is made
  1. Follow the log. Songs are found by the cart number at the front of the file name
     ("MNX3127 Mariah Carey - All I Want For Christmas Is You.wav").
  2. No repeats. Within an hour no title and no artist plays twice; nor does the first
     song repeat the last song of the hour before (the set plays in a loop, so the last
     hour counts as the one before the first). A song that breaks this, or that isn't
     in the library, is replaced by a library song of the same type (big hit, standard,
     carol) that breaks nothing and has played least so far in the set.
  3. Timing. Songs segue at onair's markers: each starts at its cue-in (no leading
     silence) as the one before reaches its segue point, where a fade-out has dropped
     12 dB; the outgoing song is then faded away over --fade seconds. Cold endings play
     to the end. If the hour's music is more than --max-stretch away from the target,
     songs are added (best fit, same no-repeat rules) or dropped (never the first) until
     it's within; then every song is sped up or slowed down by the same small amount,
     at the same pitch, so the last song ends exactly on the end mark.
  4. Level. Each song is brought to --target-db (RMS of its audible part; the default
     -17.5 comes out at about -14 LUFS), and a look-ahead limiter holds the mix's true
     peak (between samples too) under --ceiling-db.

Output, in --out: "<name> Hour 01.wav" ... (16-bit stereo, 44.1 kHz by default), a cue
sheet per hour, and "<name> playlist.csv" with every hour. --plan-only writes just the
cue sheets, to check the music before rendering. Song analysis is cached in --out.
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
import os
import re
import subprocess
import sys
import time
import wave

import numpy as np

from marketcast.audio import FFMPEG

from .library import AUDIO_EXT, analyze_samples, guess_from_name, probe

ANALYSIS_VERSION = 1


# ------------------------------------------------------------------ names
def norm_title(t: str) -> str:
    t = (t or "").lower()
    t = re.sub(r"\(.*?\)|\[.*?\]", " ", t)                 # "Happy Xmas (War Is Over)" -> "happy xmas"
    t = t.replace("&", " and ").replace("xmas", "christmas")
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    t = re.sub(r"^\s*the\s+", "", t)
    return re.sub(r"\s+", " ", t).strip()


def artist_names(a: str) -> set[str]:
    """Every performer in an artist credit: 'Pentatonix f/Whitney Houston' -> both."""
    a = (a or "").lower()
    parts = re.split(r"\s*(?:&|,|/|\+|\bf/|\bfeat\.?|\bft\.?|\bfeaturing\b|\bwith\b|\band\b|\bx\b|\bvs\.?)\s*", a)
    out = set()
    for p in parts:
        p = re.sub(r"[^a-z0-9 ]+", " ", p)
        p = re.sub(r"^\s*the\s+", "", p)
        p = re.sub(r"\s+", " ", p).strip()
        if p:
            out.add(p)
    return out


def mmss(s: str) -> float:
    m, _, sec = str(s).strip().partition(":")
    return int(m) * 60 + float(sec or 0)


def fmt(t: float) -> str:
    return f"{int(t // 60):02d}:{t % 60:04.1f}"


# ------------------------------------------------------------------ library
class Song:
    __slots__ = ("cart", "path", "title", "artist", "type", "ana", "tkey", "akeys")

    def __init__(self, cart, path, title, artist, typ, ana):
        self.cart, self.path, self.title, self.artist, self.type, self.ana = cart, path, title, artist, typ, ana
        self.tkey, self.akeys = norm_title(title), artist_names(artist)

    def play_len(self, last: bool) -> float:
        a = self.ana
        stop = a["cue_out"] if last else a["segue"]
        return max(0.0, stop - a["cue_in"])

    def clashes(self, other: "Song") -> bool:
        return self.tkey == other.tkey or bool(self.akeys & other.akeys)


_CART = re.compile(r"^([A-Za-z]{0,4}\d{3,}[A-Za-z0-9]*)\b")


def load_library(music: str | list[str], library_csv: str | None, cache_path: str, log=print,
                 info: dict[str, dict] | None = None, only: set[str] | None = None) -> dict[str, Song]:
    """Songs from one or more folders, keyed by the cart number at the front of the file name.
    info (or library_csv) overrides artist, title and type by cart; with only, other carts are
    skipped before analysis, so a big library costs nothing but the songs in use."""
    info = dict(info or {})
    if library_csv and os.path.exists(library_csv):
        with open(library_csv, encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                if r.get("Cart"):
                    info[r["Cart"].strip().upper()] = r
    try:
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
        if cache.get("version") != ANALYSIS_VERSION:
            cache = {}
    except (OSError, ValueError):
        cache = {}
    files = cache.setdefault("files", {})
    songs: dict[str, Song] = {}
    folders = [music] if isinstance(music, str) else list(music)
    names = []
    for d in folders:
        for n in sorted(os.listdir(d)):
            if os.path.splitext(n)[1].lower() not in AUDIO_EXT:
                continue
            m = _CART.match(n)
            if not m:
                log(f"  skipped (no cart number at the front): {n}")
                continue
            if only is None or m.group(1).upper() in only:
                names.append((d, n, m.group(1).upper()))
    todo = 0
    for i, (folder, name, cart) in enumerate(names):
        if cart in songs:
            continue                                    # first folder wins
        path = os.path.join(folder, name)
        st = os.stat(path)
        key = f"{st.st_size}:{int(st.st_mtime)}"
        ent = files.get(name)
        if not ent or ent.get("key") != key:
            todo += 1
            if todo == 1 or todo % 20 == 0:
                log(f"  analysing {i + 1}/{len(names)}: {name}")
            _, x = probe(path)
            ana = analyze_samples(x)
            ana.pop("envelope", None)
            ent = files[name] = {"key": key, "ana": ana}
        artist, title = guess_from_name(os.path.splitext(name)[0])
        r = info.get(cart, {})
        songs[cart] = Song(cart, path, r.get("Title") or title or name, r.get("Artist") or artist or "",
                           (r.get("Type") or "").strip().lower(), ent["ana"])
    if todo:
        cache["version"] = ANALYSIS_VERSION
        with open(cache_path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(cache, f)
        os.replace(cache_path + ".tmp", cache_path)
    return songs


def load_log(path: str) -> dict[int, list[dict]]:
    """onair music-log CSV (Air Time, Song ID, Title, Artist, Length, Category, Type) by hour."""
    hours: dict[int, list[dict]] = collections.defaultdict(list)
    with open(path, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            t = (r.get("Air Time") or r.get("Time") or "").strip()
            cart = (r.get("Song ID") or r.get("Cart") or "").strip().upper()
            if not t or not cart:
                continue
            hours[int(t.split(":")[0])].append({"cart": cart, "title": r.get("Title", ""), "artist": r.get("Artist", ""),
                                                "type": (r.get("Type") or "").strip().lower()})
    return dict(hours)


# ------------------------------------------------------------------ planning
class Planner:
    def __init__(self, songs: dict[str, Song], target: float, max_stretch: float):
        self.songs = songs
        self.target = target
        self.max = max_stretch
        self.used: collections.Counter = collections.Counter()
        self.dropped: list[dict] = []          # songs taken out of the last planned hour to fit it
        self.dropped_by_hour: list[list[dict]] = []

    @staticmethod
    def offset(items: list[dict], i: int) -> float:
        """Where song i starts, at natural speed: the segues of the songs before it."""
        return sum(it["song"].play_len(False) for it in items[:i])

    @staticmethod
    def length(items: list[dict]) -> float:
        return sum(it["song"].play_len(i == len(items) - 1) for i, it in enumerate(items))

    def rate(self, items) -> float:
        return self.length(items) / self.target

    def ok(self, song: Song, items: list[dict], skip: int | None, neighbours: list[Song]) -> bool:
        for j, it in enumerate(items):
            if j != skip and it["song"] is not None and song.clashes(it["song"]):
                return False
        return not any(song.clashes(n) for n in neighbours)

    def candidates(self, items, skip, neighbours, typ=""):
        out = [s for s in self.songs.values() if self.ok(s, items, skip, neighbours)]
        return sorted(out, key=lambda s: (self.used[s.cart], bool(typ) and s.type != typ, s.cart))

    def plan_hour(self, entries: list[dict], before: Song | None, after: Song | None) -> list[dict]:
        self.dropped = []
        items: list[dict] = []
        for e in entries:
            s = self.songs.get(e["cart"])
            items.append({"song": s, "note": "from playlist", "want": e})
        # 1. missing songs and repeats -> same-type replacements
        for i, it in enumerate(items):
            s, e = it["song"], it["want"]
            neigh = [before] if i == 0 and before else []
            if s is not None and self.ok(s, items[:i], None, neigh):
                continue
            if s is None:
                why = f"not in the library: {e['cart']}"
            elif not self.ok(s, items[:i], None, []):
                why = f"repeats a title or artist in this hour: {s.artist} - {s.title}"
            else:
                why = f"repeats the previous hour's last song: {s.artist} - {s.title}"
            want_len = s.play_len(False) if s else None
            cands = self.candidates(items, i, neigh, e["type"])   # clashes with nothing in the whole hour
            if want_len and cands:
                best_use = self.used[cands[0].cart]
                pool = [c for c in cands if self.used[c.cart] == best_use and (not e["type"] or c.type == e["type"])] \
                    or [c for c in cands if self.used[c.cart] == best_use]
                cands = sorted(pool, key=lambda c: abs(c.play_len(False) - want_len))
            if not cands:
                raise RuntimeError(f"no song in the library can replace {e['cart']} ({why})")
            it.update(song=cands[0], note=f"replaced: {why}")
        # later songs may now clash with an earlier replacement: re-check the whole hour
        for i in range(len(items)):
            neigh = ([before] if i == 0 and before else []) + ([after] if i == len(items) - 1 and after else [])
            if not self.ok(items[i]["song"], items, i, neigh):
                cands = self.candidates(items, i, neigh, items[i]["want"]["type"])
                if not cands:
                    raise RuntimeError(f"no song in the library can replace {items[i]['song'].cart}")
                items[i].update(song=cands[0], note=f"replaced: repeat of {items[i]['song'].artist} - {items[i]['song'].title}")
        # 2. timing: add or drop songs until the stretch is within bounds
        for _ in range(40):
            r = self.rate(items)
            if abs(r - 1) <= self.max:
                break
            if r > 1:   # too long: drop the song (not the first) that leaves the rate nearest 1
                best = min(range(1, len(items)), key=lambda j: abs(self.rate(items[:j] + items[j + 1:]) - 1))
                items[best]["note"] = "dropped"
                self.dropped.append(items.pop(best))
            else:       # too short: add the best-fitting song before the last one
                gap = self.target - self.length(items)
                cands = self.candidates(items, None, [after] if after else [])
                if not cands:
                    break
                least = self.used[cands[0].cart]
                pool = [c for c in cands if self.used[c.cart] <= least + 1]
                pick = min(pool, key=lambda c: (abs(min(gap, 330) - c.play_len(False)), self.used[c.cart]))
                items.insert(len(items) - 1, {"song": pick, "note": "added to fill the hour", "want": {"type": ""}})
        for it in items:
            self.used[it["song"].cart] += 1
        return items

    def plan(self, log: dict[int, list[dict]], hours: list[int]) -> list[list[dict]]:
        out = []
        self.dropped_by_hour = []
        for k, h in enumerate(hours):
            before = out[-1][-1]["song"] if out else None
            after = out[0][0]["song"] if k == len(hours) - 1 and out else None   # the set loops
            out.append(self.plan_hour(log.get(h, []), before, after))
            self.dropped_by_hour.append(self.dropped)
        if len(out) > 1 and out[-1][-1]["song"].clashes(out[0][0]["song"]):
            print("  note: the last hour's last song and the first hour's first song share a title or artist")
        return out


def load_rotation(path: str) -> dict[str, dict]:
    """Rotation CSV: Cart, Artist, Title, Category, Weight (relative plays per day)."""
    out = {}
    with open(path, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            cart = (r.get("Cart") or "").strip().upper()
            if cart:
                out[cart] = {"Artist": (r.get("Artist") or "").strip(), "Title": (r.get("Title") or "").strip(),
                             "Type": (r.get("Category") or r.get("Type") or "").strip(),
                             "weight": float(r.get("Weight") or 1)}
    return out


class RotationPlanner:
    """Builds the hours from a rotation instead of a log, spacing everything evenly.

    Each song has a weight; a song of weight w is due every W/w songs (W = all the weights),
    and every slot takes the song that is most overdue. A title (any version) and an artist
    (any credit) are due the same way from their songs' weights, and are kept at least
    `spread` of their own interval apart, and never twice in an hour. So the hits come round
    every few hours, the rest less often, and no title or artist bunches up. The set is planned
    twice through and the second pass kept, so it also spreads evenly across the loop from the
    last hour back to the first."""

    def __init__(self, songs: dict[str, Song], weights: dict[str, float], target: float,
                 max_stretch: float, spread: float = 0.7, seed: int = 7):
        self.songs = {c: s for c, s in songs.items() if weights.get(c, 0) > 0}
        self.w = {c: weights[c] for c in self.songs}
        self.target, self.max, self.spread = target, max_stretch, spread
        W = sum(self.w.values())
        self.ival = {c: W / w for c, w in self.w.items()}                  # slots between plays
        tw: dict[str, float] = collections.defaultdict(float)
        aw: dict[str, float] = collections.defaultdict(float)
        for c, s in self.songs.items():
            tw[s.tkey] += self.w[c]
            for a in s.akeys:
                aw[a] += self.w[c]
        self.tival = {k: W / v for k, v in tw.items()}
        self.aival = {k: W / v for k, v in aw.items()}
        avg = sum(s.play_len(False) * self.w[c] for c, s in self.songs.items()) / W
        self.per_hour = target / avg
        import random
        rnd = random.Random(seed)
        # a staggered start, so the first pass doesn't open with every hit at once
        self.last = {c: -rnd.random() * self.ival[c] for c in self.songs}
        self.tlast: dict[str, float] = {}
        self.alast: dict[str, float] = {}
        self.pos = 0
        self.wrap: int | None = None          # slots in the set, once known: the loop's seam is checked too
        self.first: dict[str, int] = {}       # first play in the kept pass of each song, title and artist
        self.used: collections.Counter = collections.Counter()
        self.dropped_by_hour: list[list[dict]] = []

    def due(self, c: str) -> float:
        return self.priority(c, self.pos)

    def allowed(self, s: Song, hour: list[Song], pos: int, factor: float) -> bool:
        if any(s.clashes(h) for h in hour):
            return False
        gap = max(self.per_hour * 0.75, 1.0)
        keys = [("s:" + s.cart, self.last.get(s.cart), factor * self.ival[s.cart])]
        keys.append(("t:" + s.tkey, self.tlast.get(s.tkey), max(gap, factor * self.tival[s.tkey])))
        keys += [("a:" + a, self.alast.get(a), max(gap, factor * self.aival[a])) for a in s.akeys]
        for key, last, need in keys:
            if last is not None and pos - last < need:
                return False
            if self.wrap and key in self.first and self.first[key] + self.wrap - pos < need:
                return False                  # too close to its first play when the set loops round
        return True

    def ranked(self, hour: list[Song], pos: int) -> list[str]:
        """Songs allowed in the next slot, most overdue first; separations eased only if nothing fits."""
        f = self.spread
        while True:
            c = [k for k, s in self.songs.items() if self.allowed(s, hour, pos, f)]
            if c or f < 0.05:
                return sorted(c, key=lambda k: -self.priority(k, pos))
            f *= 0.8

    def priority(self, k: str, pos: int) -> float:
        """How overdue a song is, weighted by how overdue its title and its artist are."""
        s = self.songs[k]
        song = (pos - self.last[k]) / self.ival[k]
        title = min(3.0, (pos - self.tlast.get(s.tkey, -1e9)) / self.tival[s.tkey])
        artist = min(min(3.0, (pos - self.alast.get(a, -1e9)) / self.aival[a]) for a in s.akeys)
        return song * (title * artist) ** 0.5

    def _commit(self, c: str) -> None:
        s = self.songs[c]
        if self.wrap:
            for key in ["s:" + c, "t:" + s.tkey] + ["a:" + a for a in s.akeys]:
                self.first.setdefault(key, self.pos)
        self.last[c] = self.pos
        self.tlast[s.tkey] = self.pos
        for a in s.akeys:
            self.alast[a] = self.pos
        self.pos += 1

    def _state(self):
        return dict(self.last), dict(self.tlast), dict(self.alast), self.pos, dict(self.first)

    def _restore(self, st) -> None:
        self.last, self.tlast, self.alast, self.pos = dict(st[0]), dict(st[1]), dict(st[2]), st[3]
        self.first = dict(st[4])

    def _ending(self, picked: list[str], seg: float, pool: list[str], left: float, longest: float):
        """One or two songs that end the hour on the mark, or None. Prefers a small tempo change,
        then the most overdue songs."""
        lo, hi = self.target * (1 - self.max), self.target * (1 + self.max)
        snug = self.target * self.max * 0.6
        score = lambda total, due: (abs(total - self.target) > snug, -due)
        best = None
        if left <= longest:
            for c in pool:
                total = seg + self.songs[c].play_len(True)
                if lo <= total <= hi:
                    k = score(total, self.due(c))
                    if best is None or k < best[0]:
                        best = (k, [c])
        if left <= 2 * longest:
            top = pool[:40]
            for x in top:
                sx = self.songs[x]
                if left > longest + sx.play_len(False):
                    continue
                for y in top:
                    sy = self.songs[y]
                    if y == x or sx.clashes(sy):
                        continue
                    total = seg + sx.play_len(False) + sy.play_len(True)
                    if lo <= total <= hi:
                        k = score(total, (self.due(x) + self.due(y)) / 2)
                        if best is None or k < best[0]:
                            best = (k, [x, y])
        return best[1] if best else None

    def plan_hour(self) -> list[dict]:
        lo = self.target * (1 - self.max)
        longest = max(s.play_len(True) for s in self.songs.values())
        picked: list[str] = []
        segs: list[float] = []
        states = []                                                        # state before each pick, to back up
        skip: list[set] = [set()]                                          # songs tried and abandoned per slot
        for _ in range(2000):
            seg = sum(segs)
            pool = [c for c in self.ranked([self.songs[c] for c in picked], self.pos) if c not in skip[-1]]
            end = self._ending(picked, seg, pool, self.target - seg, longest) if pool else None
            if end:
                for c in end:
                    picked.append(c); self._commit(c)
                return [{"song": self.songs[c], "note": f"rotation {self.songs[c].type}".strip()} for c in picked]
            fits = [k for k in pool if seg + self.songs[k].play_len(False) < lo]
            if fits:
                states.append(self._state())
                picked.append(fits[0]); segs.append(self.songs[fits[0]].play_len(False))
                self._commit(fits[0])
                skip.append(set())
                continue
            if not picked:
                break
            # stuck: take back the last song and try the next one in its place
            self._restore(states.pop())
            c = picked.pop(); segs.pop(); skip.pop()
            skip[-1].add(c)
        raise RuntimeError("can't fill the hour: add songs to the rotation or widen --max-stretch")

    @staticmethod
    def length(items):
        return Planner.length(items)

    def rate(self, items) -> float:
        return Planner.length(items) / self.target

    def plan(self, n_hours: int) -> list[list[dict]]:
        for _ in range(n_hours):                                          # warm-up pass, thrown away
            self.plan_hour()
        self.wrap = self.pos                                              # about as many slots again
        start = self.pos
        out = [self.plan_hour() for _ in range(n_hours)]
        self.wrap = None
        self.used = collections.Counter(it["song"].cart for h in out for it in h)
        self.dropped_by_hour = [[] for _ in out]
        return out

    @staticmethod
    def spacing(plan: list[list[dict]], min_plays: int = 4) -> dict[str, tuple[float, float]]:
        """For songs, titles and artists with min_plays or more: the tightest and the widest gap
        between plays (around the loop), as a share of even spacing. 1.0/1.0 would be perfect."""
        flat = [it["song"] for h in plan for it in h]
        n = len(flat)
        out = {}
        for name, keys in (("song", lambda s: [s.cart]), ("title", lambda s: [s.tkey]), ("artist", lambda s: s.akeys)):
            at: dict[str, list[int]] = collections.defaultdict(list)
            for i, s in enumerate(flat):
                for k in keys(s):
                    at[k].append(i)
            lo, hi = 1.0, 1.0
            for idx in at.values():
                if len(idx) >= min_plays:
                    gaps = [(b - a) % n or n for a, b in zip(idx, idx[1:] + idx[:1])]
                    lo, hi = min(lo, min(gaps) * len(idx) / n), max(hi, max(gaps) * len(idx) / n)
            out[name] = (round(lo, 2), round(hi, 2))
        return out


def plan_rotation(songs, weights, target, max_stretch, spread=0.7, n_hours=24, tries=12):
    """Plans the set from several starting points and keeps the most evenly spaced one."""
    best = None
    for seed in range(1, tries + 1):
        p = RotationPlanner(songs, weights, target, max_stretch, spread, seed=seed)
        try:
            plan = p.plan(n_hours)
        except RuntimeError:
            continue
        sp = RotationPlanner.spacing(plan)
        score = sum(hi - lo for lo, hi in sp.values()) + 2 * max(hi for _, hi in sp.values())
        if best is None or score < best[0]:
            best = (score, p, plan, sp)
    if best is None:
        raise RuntimeError("can't fill the hours: add songs to the rotation or widen --max-stretch")
    return best[1], best[2], best[3]


# ------------------------------------------------------------------ rendering
def decode(song: Song, rate: float, sr: int) -> np.ndarray:
    a = song.ana
    flt = f"atrim=start={a['cue_in']:.3f}:end={a['cue_out']:.3f},asetpts=PTS-STARTPTS"
    if abs(rate - 1) > 1e-4:
        flt += f",atempo={rate:.6f}"
    cmd = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", song.path, "-af", flt,
           "-ac", "2", "-ar", str(sr), "-f", "f32le", "pipe:1"]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)
    if res.returncode != 0:
        raise RuntimeError(f"{os.path.basename(song.path)}: {res.stderr.decode(errors='replace').strip()[-300:]}")
    return np.frombuffer(res.stdout, dtype="<f4").reshape(-1, 2).copy()


def loudness_db(x: np.ndarray, sr: int) -> float:
    m = x.mean(axis=1)
    w = sr // 20
    n = len(m) // w
    if not n:
        return -99.0
    rms = np.sqrt(np.mean(m[: n * w].reshape(n, w).astype(np.float64) ** 2, axis=1)) + 1e-9
    db = 20 * np.log10(rms)
    loud = db[db > -45]
    return float(10 * np.log10(np.mean(10 ** (loud / 10)))) if len(loud) else -99.0


def _limit(x: np.ndarray, ceiling: float, w: int) -> np.ndarray:
    """Look-ahead limiter: a gain that never lets a peak past the ceiling, smoothed over w samples.
    Peaks are measured 4x oversampled, so the ceiling holds between samples too (true peak)."""
    from scipy.ndimage import minimum_filter1d, uniform_filter1d
    from scipy.signal import resample_poly
    peak = np.abs(resample_poly(x, 4, 1, axis=0)).max(axis=1)[: 4 * len(x)].reshape(-1, 4).max(axis=1)
    need = np.minimum(1.0, ceiling / np.maximum(peak, 1e-9)).astype(np.float32)
    if need.min() >= 1.0:
        return x
    g = minimum_filter1d(need, size=2 * w + 1, mode="nearest")
    g = uniform_filter1d(g, size=w, mode="nearest")
    g = np.minimum(g, need)       # never above what the peak itself needs
    return x * g[:, None]


def render_hour(items: list[dict], target: float, path: str, sr: int, target_db: float, ceiling_db: float,
                fade_s: float) -> dict:
    rate = Planner.length(items) / target
    total = int(round(target * sr))
    clips = []                     # (start frame, audio): each song is parked in a file next to the
    spool = path + ".songs"        # output and read back memory-mapped, so an hour never needs ~1 GB of RAM
    os.makedirs(spool, exist_ok=True)
    pos = 0.0
    ceiling = 10 ** (ceiling_db / 20)
    for i, it in enumerate(items):
        s = it["song"]
        last = i == len(items) - 1
        x = decode(s, rate, sr)
        span = s.ana["cue_out"] - s.ana["cue_in"]
        k = len(x) / (span * sr) if span > 0 else 1.0        # actual output frames per source frame (≈ 1/rate)
        g = 10 ** (max(-12.0, min(8.0, target_db - loudness_db(x, sr))) / 20)
        x *= g
        it["gain_db"] = round(20 * np.log10(g), 1)
        if not last:
            seg = int(round((s.ana["segue"] - s.ana["cue_in"]) * sr * k))
            fl = int(fade_s * sr)
            if seg < len(x) and len(x) - seg > fl:          # fade the outgoing song away under the next one
                curve = 0.5 + 0.5 * np.cos(np.linspace(0, np.pi, fl, dtype=np.float32))
                x[seg:seg + fl] *= curve[:, None]
                x = x[:seg + fl]
            start = int(round(pos))
            pos += seg
        else:
            start = total - len(x)                            # the last song ends exactly on the end mark
        tail = min(len(x), int(0.05 * sr))                    # no click where a clip stops
        x[len(x) - tail:] *= np.linspace(1, 0, tail, dtype=np.float32)[:, None]
        it["start_s"] = start / sr
        it["on_air_s"] = (len(x) if last else seg) / sr
        f = os.path.join(spool, f"{i:02d}.npy")
        np.save(f, x)
        del x
        clips.append((start, np.load(f, mmap_mode="r")))
    gap = clips[-1][0] - (clips[-2][0] + int(round((items[-2]["on_air_s"]) * sr))) if len(clips) > 1 else 0
    if clips[0][0] < 0 or (len(clips) > 1 and clips[-1][0] < clips[-2][0]):
        raise RuntimeError("the hour doesn't fit: check the songs' markers")
    # mix and write in blocks, with look-ahead margin for the limiter
    blk, w = sr * 10, int(0.005 * sr)
    tmp = path + ".part"
    peak, clipped = 0.0, 0
    rng = np.random.default_rng(1)
    with wave.open(tmp, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        for b0 in range(0, total, blk):
            b1 = min(total, b0 + blk)
            a0, a1 = max(0, b0 - 4 * w), min(total, b1 + 4 * w)
            mix = np.zeros((a1 - a0, 2), np.float32)
            for st, x in clips:
                lo, hi = max(a0, st), min(a1, st + len(x))
                if hi > lo:
                    mix[lo - a0:hi - a0] += x[lo - st:hi - st]
            mix = _limit(mix, ceiling, w)[b0 - a0:b0 - a0 + (b1 - b0)]
            peak = max(peak, float(np.abs(mix).max()) if len(mix) else 0.0)
            dither = (rng.random(mix.shape, dtype=np.float32) - rng.random(mix.shape, dtype=np.float32)) / 32768
            pcm = np.clip(np.round((mix + dither) * 32767), -32768, 32767)
            clipped += int(np.count_nonzero(np.abs(pcm) >= 32767))
            wf.writeframes(pcm.astype("<i2").tobytes())
    os.replace(tmp, path)
    x = None                       # drop the last memory-mapped song too, so its file can be removed
    clips.clear()
    import gc
    import shutil
    gc.collect()
    shutil.rmtree(spool, ignore_errors=True)
    return {"rate": rate, "frames": total, "peak_db": round(20 * np.log10(peak + 1e-12), 2),
            "clipped": clipped, "last_gap_s": round(gap / sr, 3)}


# ------------------------------------------------------------------ output
def open_csv(path: str):
    """Open a CSV for writing; if it's open in Excel (locked), write '<name> (new).csv' instead."""
    try:
        return open(path, "w", newline="", encoding="utf-8-sig")
    except PermissionError:
        alt = os.path.splitext(path)[0] + " (new).csv"
        print(f"  {os.path.basename(path)} is open in another program: wrote {os.path.basename(alt)} instead")
        return open(alt, "w", newline="", encoding="utf-8-sig")


def write_cues(items, path, start_mark: float, rate: float, title: str) -> None:
    with open_csv(path) as f:
        w = csv.writer(f)
        w.writerow(["#", "Air time", "In file", "Cart", "Artist", "Title", "Type", "Length", "On air", "Gain dB", "Note"])
        for i, it in enumerate(items):
            s = it["song"]
            t = it.get("start_s", Planner.offset(items, i) / rate)
            onair = it.get("on_air_s", s.play_len(i == len(items) - 1) / rate)
            w.writerow([i + 1, fmt(start_mark + t), fmt(t), s.cart, s.artist, s.title, s.type,
                        fmt(s.ana["duration"]), fmt(onair), it.get("gain_db", ""), it["note"]])


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m onair.mixdown", description=__doc__.split("\n\n")[0])
    p.add_argument("--music", required=True, action="append",
                   help="folder of song files named 'CART ...' (repeat for more folders; the first wins)")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--log", help="music log CSV to follow (onair format: Air Time, Song ID, ..., Type)")
    src.add_argument("--rotation", help="rotation CSV (Cart, Artist, Title, Category, Weight): build the hours "
                                        "from it, every title and artist spread evenly across the set")
    p.add_argument("--set-hours", type=int, default=24, help="hours to build from a rotation (default 24)")
    p.add_argument("--tries", type=int, default=12,
                   help="with --rotation: plans to try, keeping the most evenly spaced (default 12)")
    p.add_argument("--spread", type=float, default=0.7,
                   help="with --rotation: least gap between plays of a title or artist, as a share of its "
                        "even spacing (default 0.7)")
    p.add_argument("--library-csv", help="optional CSV with Cart, Artist, Title, Type (overrides file names)")
    p.add_argument("--out", required=True, help="folder for the hour files and cue sheets")
    p.add_argument("--name", default="Mixdown", help='file name prefix, e.g. "Christmas 24x7"')
    p.add_argument("--hours", default="0-23", help="log hours to use, in order: 0-23, or 6,7,8 (default 0-23)")
    p.add_argument("--start", default="06:00", help="music starts at mm:ss past the hour (default 06:00)")
    p.add_argument("--end", default="59:50", help="music ends at mm:ss past the hour (default 59:50)")
    p.add_argument("--max-stretch", type=float, default=2.5, help="most a song is sped up or slowed, %% (default 2.5)")
    p.add_argument("--fade", type=float, default=3.0, help="seconds an outgoing song fades under the next (default 3)")
    p.add_argument("--target-db", type=float, default=-17.5, help="song level, dB RMS (default -17.5, about -14 LUFS)")
    p.add_argument("--ceiling-db", type=float, default=-1.2, help="true-peak limit, dBTP (default -1.2)")
    p.add_argument("--rate", type=int, default=44100, help="sample rate of the files (default 44100)")
    p.add_argument("--plan-only", action="store_true", help="write the cue sheets only, no audio")
    p.add_argument("--render", help="render only these hour numbers of the set (1-based, e.g. 3,7 or 6-24), after planning all")
    a = p.parse_args(argv)

    hours = []
    for part in a.hours.split(","):
        lo, _, hi = part.partition("-")
        hours += list(range(int(lo), int(hi) + 1)) if hi else [int(lo)]
    start_mark, end_mark = mmss(a.start), mmss(a.end)
    target = end_mark - start_mark
    if target <= 60:
        p.error("the end mark must be well after the start mark")
    os.makedirs(a.out, exist_ok=True)

    print(f"Library: {'; '.join(a.music)}")
    cache = os.path.join(a.out, ".mixdown-analysis.json")
    if a.rotation:
        rot = load_rotation(a.rotation)
        songs = load_library(a.music, a.library_csv, cache, info=rot, only=set(rot))
        missing = sorted(set(rot) - set(songs))
        if missing:
            print(f"  not found in the music folders: {', '.join(missing)}")
        print(f"  {len(songs)} rotation songs")
        planner, plan, sp = plan_rotation(songs, {c: r["weight"] for c, r in rot.items()}, target,
                                          a.max_stretch / 100, a.spread, a.set_hours, a.tries)
        hours = list(range(a.set_hours))
        print("  spacing (tightest-widest gap, 1.0 = perfectly even): "
              + ", ".join(f"{k}s {lo:.2f}-{hi:.2f}" for k, (lo, hi) in sp.items()))
    else:
        songs = load_library(a.music, a.library_csv, cache)
        print(f"  {len(songs)} songs")
        planner = Planner(songs, target, a.max_stretch / 100)
        plan = planner.plan(load_log(a.log), hours)

    only = None
    if a.render:
        only = set()
        for part in a.render.split(","):
            lo, _, hi = part.partition("-")
            only |= set(range(int(lo), int(hi) + 1)) if hi else {int(lo)}
    summary = []
    for n, (h, items) in enumerate(zip(hours, plan), 1):
        label = f"{a.name} Hour {n:02d}"
        rate = planner.rate(items)
        info = {}
        if not a.plan_only and (only is None or n in only):
            t0 = time.time()
            info = render_hour(items, target, os.path.join(a.out, label + ".wav"), a.rate, a.target_db,
                               a.ceiling_db, a.fade)
            info["secs"] = round(time.time() - t0, 1)
        write_cues(items, os.path.join(a.out, label + " cue sheet.csv"), start_mark, rate, label)
        changes = collections.Counter(it["note"].split(":")[0] for it in items
                                      if it["note"] != "from playlist" and not it["note"].startswith("rotation"))
        if planner.dropped_by_hour[n - 1]:
            changes["dropped to fit"] = len(planner.dropped_by_hour[n - 1])
        print(f"{label}: {'' if a.rotation else f'log hour {h:02d}, '}{len(items)} songs, tempo {100 * (1 / rate - 1):+.2f}% "
              f"({', '.join(f'{v} {k}' for k, v in changes.items()) or ('from rotation' if a.rotation else 'as logged')})"
              + (f", peak {info['peak_db']} dBFS, {info['secs']} s" if info else ""))
        for i, it in enumerate(items):
            s = it["song"]
            summary.append([n, h, i + 1, fmt(start_mark + it.get("start_s", Planner.offset(items, i) / rate)),
                            s.cart, s.artist, s.title, s.type, it["note"]])
    with open_csv(os.path.join(a.out, f"{a.name} playlist.csv")) as f:
        w = csv.writer(f)
        w.writerow(["Hour", "Log hour", "#", "Air time", "Cart", "Artist", "Title", "Type", "Note"])
        w.writerows(summary)
    plays = planner.used
    print(f"{sum(plays.values())} plays of {len(plays)} different songs; most plays of one song: "
          f"{max(plays.values()) if plays else 0}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
