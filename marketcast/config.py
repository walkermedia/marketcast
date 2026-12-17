"""Config loading: defaults <- station YAML <- market_defaults <- each market.

One file can describe several radio networks:

  media_root / data_dir / output_dir / http / hls / cache    shared by every network
  networks:
    - id: channelq                 # letters, digits, - and _
      name: ChannelQ
      source: {...}                # each network: its own feed, cues, clocks,
      triggers: [...]              # schedule, market defaults and markets
      gpio / udp / engine / clocks / schedule / market_defaults / markets

Other keys at the top level are defaults every network inherits (a network's own
value wins). A file without `networks:` is one network called "main", as before.
Market ids must be unique across all networks (they name the streams: /hls/<id>/).
"""
from __future__ import annotations

import copy
import glob
import os
import re

import yaml

DEFAULT_TRIGGERS = [
    # ChannelQ-style cue strings in StreamTitle. Adjust to whatever the network actually sends.
    # Optional key=value tokens anywhere in the text: id=<break id> dur=<seconds> cat=<liner category>
    {"match": r"^\s*(?:BREAK_START|SPOTBREAK|BREAK(?![\s_-]*(?:END|ID)\b))\b", "action": "break_start"},
    {"match": r"^\s*(?:BREAK_END|ENDBREAK|REJOIN|BREAK[\s-]+END)\b", "action": "break_end"},
    {"match": r"^\s*(?:LEGAL_ID|LEGALID|STATION_ID|TOH_ID|(?:LEGAL|STATION|BREAK)[\s-]+ID)\b", "action": "legal_id"},
    {"match": r"^\s*(?:LINER|IMAGING|SWEEPER)\b", "action": "liner"},
]

DEFAULTS = {
    "media_root": "/media",
    "data_dir": "/data",
    "output_dir": "/hls",
    "http": {"host": "0.0.0.0", "port": 8080, "token": None, "token_role": "operator"},
    "engine": {"block_ms": 50, "prebuffer_s": 2.0, "max_buffer_s": 8.0, "cue_offset_ms": 0,
               "prefetch_lookahead_s": 180},
    "source": {"type": "icecast", "urls": [], "fire_initial_cue": False, "reconnect_s": 2, "timeout_s": 10},
    "triggers": DEFAULT_TRIGGERS,
    "gpio": None,
    "udp": None,          # raw UDP cue messages, e.g. {port: 5005, map: [...]} (see udpcues.py)
    "cache": {"budget_mb": 1024, "workers": 2, "normalize_lufs": None},
    "hls": {"mode": "packed_aac", "codec": "aac", "bitrate": "128k", "sample_rate": 48000, "channels": 2,
            "segment_s": 6, "list_size": 15, "keep_extra": 5, "start_offset": 0, "metadata": True,
            "segment_dir": "segments", "segment_prefix": "segment-", "playlist": "index.m3u8"},
    "clocks": {},
    "schedule": {},
    "market_defaults": {
        "timezone": "America/New_York",
        # Where each market's audio goes: "hls" (served here at /hls/<market>/) and/or
        # "icecast" (pushed to the Icecast server below). Override per market.
        "outputs": ["hls"],
        "icecast": {
            "host": None, "port": 8000, "tls": False,
            "mount": "/{market}", "user": "source", "password": None,
            "format": "mp3", "bitrate": "128k", "sample_rate": None, "channels": 2,
            "name": "{name}", "description": "", "genre": "", "url": "", "public": False,
            "metadata": True, "admin_user": None, "admin_password": None, "legacy": False,
        },
        "categories": {
            "liners": {"path": "{market}/liners", "mode": "shuffle"},
            "legal_ids": {"path": "{market}/legal_ids"},
            "spots": {"path": "{market}/spots"},
            "fill": {"path": "{market}/fill", "mode": "shuffle"},
            "fallback": {"path": "{market}/fallback", "mode": "shuffle"},
            # Played as the last item of every local break, then the network returns.
            # Empty (the default) = breaks end straight back to the network.
            "rejoin": {"path": ["{market}/rejoin", "_shared/rejoin"], "mode": "shuffle"},
        },
        "traffic_dir": "{market}/traffic",
        "mix": {},
        "legal_id_failsafe": {"enabled": True, "deadline": "02:00", "window_before": "05:00"},
        "fallback": {"category": "fallback", "after_s": 10},
    },
    "markets": [],
    "markets_dir": None,
}


def deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _subst(obj, mapping: dict):
    if isinstance(obj, str):
        for k, v in mapping.items():
            obj = obj.replace("{" + k + "}", str(v))
        return obj
    if isinstance(obj, list):
        return [_subst(x, mapping) for x in obj]
    if isinstance(obj, dict):
        return {k: _subst(v, mapping) for k, v in obj.items()}
    return obj


def _under(root: str, p: str) -> str:
    return p if os.path.isabs(p) else os.path.join(root, p)


def http_port_env() -> int | None:
    """MARKETCAST_HTTP_PORT (set by the Docker image) pins the port the web server listens on."""
    v = os.environ.get("MARKETCAST_HTTP_PORT", "").strip()
    if not v:
        return None
    if not v.isdigit() or not 0 < int(v) < 65536:
        raise ValueError(f"MARKETCAST_HTTP_PORT={v!r} is not a port number")
    return int(v)


SHARED_KEYS = ("media_root", "data_dir", "output_dir", "http", "hls", "cache")
NOT_INHERITED = ("markets", "markets_dir", "networks")
_NET_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def network_user_configs(user: dict) -> list[tuple[str, str, dict]]:
    """Split a user config into (network id, name, that network's user config).

    Each network's config = shared keys + top-level defaults + its own section."""
    if not isinstance(user, dict):
        raise ValueError("config must be a mapping at the top level")
    nets = user.get("networks")
    if nets is None:
        return [("main", str(user.get("name") or "main"), user)]
    if not isinstance(nets, list) or not nets:
        raise ValueError("networks: must be a list with at least one network")
    shared = {k: user[k] for k in SHARED_KEYS if k in user}
    inherited = {k: v for k, v in user.items() if k not in SHARED_KEYS and k not in NOT_INHERITED and k != "name"}
    out, seen = [], set()
    for i, n in enumerate(nets, 1):
        if not isinstance(n, dict):
            raise ValueError(f"networks: entry {i} must be a mapping with an id")
        nid = str(n.get("id") or "")
        if not _NET_ID.match(nid):
            raise ValueError(f"networks: entry {i} needs an id of letters, digits, - or _ (got {nid!r})")
        if nid in seen:
            raise ValueError(f"networks: duplicate network id {nid!r}")
        seen.add(nid)
        own = {k: v for k, v in n.items() if k not in ("id", "name")}
        bad = [k for k in own if k in SHARED_KEYS]
        if bad:
            raise ValueError(f"network {nid}: {', '.join(bad)} is shared by every network; set it at the top level")
        merged = deep_merge(inherited, own)
        for k in ("triggers",):  # lists: the network's own replaces the inherited one
            if k in own:
                merged[k] = own[k]
        out.append((nid, str(n.get("name") or nid), {**shared, **merged}))
    return out


def build_networks(user: dict, base_dir: str, only_markets: list[str] | None = None) -> list[dict]:
    """Every network's full config (see build_config), each tagged with _network {id, name}."""
    parts = network_user_configs(user)
    multi = "networks" in user
    cfgs, owner = [], {}
    for nid, name, nuser in parts:
        try:
            cfg = build_config(nuser, base_dir, only_markets, allow_empty=multi, env_source=not multi)
        except ValueError as e:
            raise ValueError(f"network {nid}: {e}" if multi else str(e)) from None
        for m in cfg["markets"]:
            if m["id"] in owner:
                raise ValueError(f"market id {m['id']!r} is used by networks {owner[m['id']]} and {nid}: "
                                 "market ids must be unique (they name the streams)")
            owner[m["id"]] = nid
        cfg["_network"] = {"id": nid, "name": name}
        cfgs.append(cfg)
    if not any(c["markets"] for c in cfgs):
        raise ValueError("no markets configured (check `markets`, `markets_dir` or MARKETS env)")
    if only_markets or os.environ.get("MARKETS"):
        cfgs = [c for c in cfgs if c["markets"]] or cfgs  # sharding: skip networks with nothing to run here
    return cfgs


def load_networks(path: str, only_markets: list[str] | None = None) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        user = yaml.safe_load(f) or {}
    cfgs = build_networks(user, os.path.dirname(os.path.abspath(path)), only_markets)
    for c in cfgs:
        c["_path"] = os.path.abspath(path)
        c["_only"] = only_markets
    return cfgs


def load_config(path: str, only_markets: list[str] | None = None) -> dict:
    """The first (or only) network's config. Multi-network callers use load_networks."""
    return load_networks(path, only_markets)[0]


def build_config(user: dict, base_dir: str, only_markets: list[str] | None = None,
                 allow_empty: bool = False, env_source: bool = True) -> dict:
    """Merge a user config (as parsed from YAML) over the defaults and expand every market."""
    if not isinstance(user, dict):
        raise ValueError("config must be a mapping at the top level")
    cfg = deep_merge(DEFAULTS, user)
    if "triggers" in user:
        cfg["triggers"] = user["triggers"]
    for key, env in (("media_root", "MEDIA_ROOT"), ("data_dir", "DATA_DIR"), ("output_dir", "HLS_DIR")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    if env_source and os.environ.get("SOURCE_URL"):
        cfg["source"]["urls"] = [u.strip() for u in os.environ["SOURCE_URL"].split(",") if u.strip()]
    if os.environ.get("API_TOKEN"):
        cfg["http"]["token"] = os.environ["API_TOKEN"]
    if http_port_env() is not None:
        # In a container the listening port is part of the deployment (port mapping,
        # health check), not something the web UI may change.
        cfg["http"]["port"] = http_port_env()

    raw_markets = list(cfg.get("markets") or [])
    if cfg.get("markets_dir"):
        mdir = cfg["markets_dir"] if os.path.isabs(cfg["markets_dir"]) else os.path.join(base_dir, cfg["markets_dir"])
        for fn in sorted(glob.glob(os.path.join(mdir, "*.y*ml"))):
            with open(fn, encoding="utf-8") as f:
                m = yaml.safe_load(f) or {}
            m.setdefault("id", os.path.splitext(os.path.basename(fn))[0])
            raw_markets.append(m)

    env_only = os.environ.get("MARKETS")
    only = only_markets or ([x.strip() for x in env_only.split(",") if x.strip()] if env_only else None)

    markets, seen = [], set()
    for m in raw_markets:
        if isinstance(m, str):
            m = {"id": m}
        if not m.get("id"):
            raise ValueError("every market needs an id")
        mid = str(m["id"])
        if mid in seen:
            raise ValueError(f"duplicate market id {mid!r}")
        seen.add(mid)
        if only and mid not in only:
            continue
        merged = deep_merge(cfg["market_defaults"], m)
        merged.setdefault("clocks", cfg["clocks"])
        merged.setdefault("schedule", cfg["schedule"])
        if m.get("clocks"):
            merged["clocks"] = deep_merge(cfg["clocks"], m["clocks"])
        merged = _subst(merged, {"market": mid, **{k: v for k, v in m.items() if isinstance(v, (str, int))}})
        root = cfg["media_root"]
        for c in merged.get("categories", {}).values():
            paths = c["path"] if isinstance(c["path"], list) else [c["path"]]
            c["path"] = [_under(root, p) for p in paths]
        if merged.get("traffic_dir"):
            merged["traffic_dir"] = _under(root, merged["traffic_dir"])
            merged["traffic_media_dir"] = _under(root, merged.get("traffic_media_dir") or f"{mid}/spots")
        markets.append(merged)
    if not markets and not allow_empty:
        raise ValueError("no markets configured (check `markets`, `markets_dir` or MARKETS env)")
    cfg["markets"] = markets
    return cfg
