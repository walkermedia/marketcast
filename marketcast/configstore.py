"""Reading, validating and safely saving the station config for the web UI.

- Validation builds everything the engine would (markets, clocks, schedule,
  triggers, GPIO map, source) in memory, so a bad edit is refused before it
  touches the file.
- Saving goes through ruamel.yaml round-tripping, so comments and layout in the
  hand-written YAML survive edits made from the UI. Every save keeps a
  timestamped backup in <config dir>/.backups/.
- `restart_keys` changes (input, relays, HLS, ...) need an engine restart;
  everything else (clocks, schedule, markets' settings, mix, triggers) is
  applied live without dropping the streams.
"""
from __future__ import annotations

import copy
import io
import os
import time
from zoneinfo import ZoneInfo

import yaml
from ruamel.yaml import YAML
import re

from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

# Plain strings that a YAML 1.1 reader (PyYAML, used by the engine) would turn into
# something else: "45:00" -> 2700 (base 60), "on"/"no" -> booleans, "1e3" -> float...
_YAML11_AMBIGUOUS = re.compile(
    r"^(?:[-+]?\d+(?::[0-5]?\d)+(?:\.\d*)?|y|Y|yes|Yes|YES|n|N|no|No|NO|true|True|TRUE|false|False|FALSE"
    r"|on|On|ON|off|Off|OFF|null|Null|NULL|~|[-+]?(?:\d[\d_]*)?\.?\d+(?:[eE][-+]?\d+)?|0x[0-9a-fA-F]+|0o?[0-7]+)$")

from .clock import Schedule, build_clocks
from .config import build_config, build_networks, network_user_configs

RESTART_KEYS = {"source", "gpio", "hls", "http", "engine", "cache", "media_root", "data_dir",
                "output_dir", "markets_dir"}


def _ry() -> YAML:
    ry = YAML()
    ry.preserve_quotes = True
    ry.width = 4096
    ry.indent(mapping=2, sequence=4, offset=2)
    ry.representer.add_representer(
        type(None), lambda r, d: r.represent_scalar("tag:yaml.org,2002:null", "null"))
    return ry


def _merge_into(target, new):
    """Update a ruamel tree in place to equal `new`, keeping comments/flow style where possible."""
    if isinstance(target, CommentedMap) and isinstance(new, dict):
        for k in [k for k in target if k not in new]:
            del target[k]
        for k, v in new.items():
            if k in target and isinstance(target[k], (CommentedMap, CommentedSeq)) and isinstance(v, (dict, list)):
                target[k] = _merge_into(target[k], v)
            else:
                target[k] = _to_ruamel(v, like=target.get(k))
        return target
    if isinstance(target, CommentedSeq) and isinstance(new, list):
        for i, v in enumerate(new):
            if i < len(target):
                old = target[i]
                if isinstance(old, (CommentedMap, CommentedSeq)) and isinstance(v, (dict, list)):
                    target[i] = _merge_into(old, v)
                else:
                    target[i] = _to_ruamel(v, like=old)
            else:
                sib = target[i - 1] if i else None
                target.append(_to_ruamel(v, like=sib))
        del target[len(new):]
        return target
    return _to_ruamel(new, like=target)


def _to_ruamel(v, like=None):
    if isinstance(v, str) and not isinstance(v, DoubleQuotedScalarString) and (v == "" or _YAML11_AMBIGUOUS.match(v)):
        return DoubleQuotedScalarString(v)
    if isinstance(v, dict):
        m = CommentedMap()
        for k, x in v.items():
            m[k] = _to_ruamel(x)
        if isinstance(like, CommentedMap) and like.fa.flow_style():
            m.fa.set_flow_style()
        return m
    if isinstance(v, list):
        s = CommentedSeq(_to_ruamel(x) for x in v)
        if isinstance(like, CommentedSeq) and like.fa.flow_style():
            s.fa.set_flow_style()
        elif v and all(not isinstance(x, (dict, list)) for x in v) and len(v) <= 8:
            s.fa.set_flow_style()
        return s
    return v


def _prune(o):
    """Treat missing, null, {} and [] alike when deciding what changed."""
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            p = _prune(v)
            if p is None or p == {} or p == []:
                continue
            out[k] = p
        return out
    if isinstance(o, list):
        return [_prune(x) for x in o]
    return o


class ConfigStore:
    def __init__(self, path: str, only_markets=None):
        self.path = os.path.abspath(path)
        self.base_dir = os.path.dirname(self.path)
        self.only = only_markets

    def read(self) -> tuple[str, dict]:
        with open(self.path, encoding="utf-8") as f:
            text = f.read()
        return text, self.parse(text)

    @staticmethod
    def parse(text: str) -> dict:
        try:
            data = yaml.safe_load(text) or {}
        except yaml.YAMLError as e:
            raise ValueError(f"YAML syntax error: {e}") from None
        if not isinstance(data, dict):
            raise ValueError("config must be a mapping at the top level")
        return data

    @property
    def writable(self) -> bool:
        return os.access(self.path, os.W_OK) and os.access(self.base_dir, os.W_OK)

    def validate(self, user: dict, current: dict | None = None) -> dict:
        """Check a whole user config. `cfg` in the result is the list of every network's full config."""
        errors: list[str] = []
        warnings: list[str] = []
        cfgs = None
        try:
            cfgs = build_networks(copy.deepcopy(user), self.base_dir, self.only)
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))
        multi = isinstance(user, dict) and "networks" in user
        if cfgs:
            mounts: dict[tuple, str] = {}
            ports: dict[int, str] = {}
            for cfg in cfgs:
                cfg["_user_http"] = user.get("http") if isinstance(user.get("http"), dict) else {}
                name = cfg["_network"]["name"]
                w: list[str] = []
                e = self._check_objects(cfg, w, mounts)
                pre = f"{name}: " if multi else ""
                errors += [pre + x for x in e]
                warnings += [pre + x for x in w]
                u = cfg.get("udp") or {}
                if isinstance(u, dict) and u.get("port"):
                    port = int(u["port"])
                    if port in ports:
                        errors.append(f"{name}: UDP cue port {port} is already used by {ports[port]}: "
                                      "each network needs its own port")
                    ports[port] = name
            errors = list(dict.fromkeys(errors))
            warnings = list(dict.fromkeys(warnings))
        pu, pc = _prune(user), _prune(current or {})
        changed = sorted(k for k in set(pu) | set(pc) if pc.get(k) != pu.get(k))
        restart = self._restart_needed(user, current) if current is not None and cfgs else \
            [k for k in changed if k in RESTART_KEYS]
        return {"ok": not errors, "errors": errors, "warnings": warnings, "changed": changed,
                "restart_needed": restart, "cfg": cfgs}

    @staticmethod
    def _restart_needed(user: dict, current: dict) -> list[str]:
        """What in this change can't apply live, network by network."""
        try:
            new = {nid: (name, c) for nid, name, c in network_user_configs(user)}
            old = {nid: (name, c) for nid, name, c in network_user_configs(current)}
        except ValueError:
            return ["networks"]
        multi = "networks" in user or "networks" in current
        if set(new) != set(old):
            return ["networks (added/removed)"]
        out: list[str] = []
        for nid, (name, nu) in new.items():
            oc = old[nid][1]
            pu, pc = _prune(nu), _prune(oc)
            keys = sorted(k for k in set(pu) | set(pc) if pc.get(k) != pu.get(k))
            r = [k for k in keys if k in RESTART_KEYS]
            if "udp" in keys:
                # The rules apply live; only switching the listener on/off or moving it needs a restart.
                def listener(c):
                    u = (c or {}).get("udp") or {}
                    return (u.get("port") or None, u.get("bind") or "0.0.0.0") if isinstance(u, dict) else (None, None)
                if listener(nu) != listener(oc):
                    r.append("udp")
            ids = lambda c: {str(m["id"] if isinstance(m, dict) else m) for m in c.get("markets") or []}  # noqa: E731
            if ids(nu) != ids(oc):
                r.append("markets (added/removed)")
            out += [f"{name}: {k}" if multi else k for k in r]
        return list(dict.fromkeys(out))

    @staticmethod
    def _check_objects(cfg: dict, warnings: list[str], mounts: dict | None = None) -> list[str]:
        from .gpio import LwrpGpio
        from .source import PcmBuffer, make_source
        from .triggers import TriggerParser
        errs = []
        try:
            parser = TriggerParser(cfg["triggers"])
        except Exception as e:  # noqa: BLE001
            errs.append(f"triggers: {e}")
            parser = TriggerParser([])
        try:
            make_source(cfg["source"], parser, PcmBuffer(1, 2), 0)
        except Exception as e:  # noqa: BLE001
            errs.append(f"source: {e}")
        g = cfg.get("gpio") or {}
        if g and not g.get("host"):
            errs.append("gpio: relay cues are switched on but no GPIO node IP is set")
        if g.get("host"):
            try:
                LwrpGpio(g, lambda c: None)
            except Exception as e:  # noqa: BLE001
                errs.append(f"gpio: {e}")
        u = cfg.get("udp") or {}
        if u:
            from .udpcues import UdpCues
            if not isinstance(u, dict):
                errs.append("udp: must be a mapping")
            elif not u.get("port"):
                if u.get("map"):
                    warnings.append("udp: rules are set but no port, so UDP cues are off")
            else:
                try:
                    UdpCues(u, lambda c: None)
                except Exception as e:  # noqa: BLE001
                    errs.append(f"udp: {e}")
                if not u.get("map"):
                    warnings.append("udp: listening, but no rules yet: messages are shown on Status but do nothing")
        from .engine import Engine
        sends_rejoin = Engine._feed_sends_rejoin(cfg)
        mounts = {} if mounts is None else mounts
        for m in cfg["markets"]:
            mid = m["id"]
            try:
                ZoneInfo(m.get("timezone", "UTC"))
            except Exception:  # noqa: BLE001
                errs.append(f"market {mid}: unknown timezone {m.get('timezone')!r}")
            mix = m.get("mix") or {}
            rv = mix.get("rejoin_mix")
            if rv is not None and str(rv).lower() not in ("over", "clear"):
                errs.append(f"market {mid}: mix.rejoin_mix must be over or clear, not {rv!r}")
            for key in ("rejoin_duck_db", "rejoin_db"):
                if mix.get(key) is not None and not isinstance(mix.get(key), (int, float)):
                    errs.append(f"market {mid}: mix.{key} must be a number of dB, like -12")
            for k in ("liner", "legal_id"):
                v = mix.get(f"{k}_mix")
                if v is not None and str(v).lower() not in ("over", "under"):
                    errs.append(f"market {mid}: mix.{k}_mix must be over or under, not {v!r}")
                u = mix.get(f"{k}_under_db")
                if u is not None and not isinstance(u, (int, float)):
                    errs.append(f"market {mid}: mix.{k}_under_db must be a number of dB, like -12")
            try:
                clocks = build_clocks(m.get("clocks"))
                if clocks:
                    Schedule(clocks, m.get("schedule"))
                for c in clocks.values():
                    for s in c.slots:
                        if not 0 <= s.offset_s < 3600:
                            errs.append(f"clock {c.name} break {s.name}: time must be 00:00-59:59")
                        if s.max_duration_s is not None and float(s.max_duration_s) <= 0:
                            errs.append(f"clock {c.name} break {s.name}: length must be > 0")
                        for cat, _ in s.items:
                            if cat not in (m.get("categories") or {}):
                                errs.append(f"clock {c.name} break {s.name}: market {mid} has no category {cat!r}")
                if not sends_rejoin and not (m.get("mix") or {}).get("default_break_s"):
                    missing = sorted({f"{c.name}/{s.name}" for c in clocks.values() for s in c.slots
                                      if not s.max_duration_s})
                    if missing:
                        warnings.append(f"{mid}: feed sends no rejoin and these breaks have no length: "
                                        + ", ".join(missing))
                warnings.extend(ConfigStore._empty_categories(m, clocks))
                errs.extend(ConfigStore._check_outputs(m, mounts))
            except Exception as e:  # noqa: BLE001
                errs.append(f"market {mid}: {e}")
        from .config import http_port_env
        pinned = http_port_env()
        wanted = (cfg.get("_user_http") or {}).get("port")
        if pinned is not None and wanted not in (None, pinned):
            warnings.append(f"http.port {wanted} is ignored: this container always listens on {pinned}. "
                            "To change the address people browse to, change MARKETCAST_PORT on the stack.")
        if cfg["http"].get("token_role") not in (None, "viewer", "operator", "editor", "admin"):
            errs.append("http.token_role must be viewer, operator, editor or admin")
        # Collapse identical per-market messages.
        return list(dict.fromkeys(errs))

    @staticmethod
    def _check_outputs(m: dict, mounts: dict) -> list[str]:
        from .engine import Engine
        from .output import IcecastOutput
        mid = m["id"]
        kinds = m.get("outputs") or ["hls"]
        kinds = [kinds] if isinstance(kinds, str) else kinds
        bad = [k for k in kinds if k not in ("hls", "icecast")]
        if bad:
            return [f"market {mid}: unknown output {bad[0]!r} (use hls and/or icecast)"]
        if not kinds:
            return [f"market {mid}: has no outputs (choose hls and/or icecast)"]
        ice = Engine.output_spec(m)["icecast"]
        if not ice:
            return []
        errs = []
        try:
            from .output import normalize_icecast_server
            normalize_icecast_server((m.get("icecast") or {}))
        except ValueError as e:
            errs.append(f"market {mid}: Icecast {e}")
        if not ice.get("host"):
            errs.append(f"market {mid}: Icecast output needs a server host")
        if not ice.get("password"):
            errs.append(f"market {mid}: Icecast output needs the source password")
        fmt = str(ice.get("format") or "mp3").lower()
        if fmt not in IcecastOutput.FORMATS:
            errs.append(f"market {mid}: Icecast format must be one of {', '.join(IcecastOutput.FORMATS)}")
        if not re.fullmatch(r"\d+(\.\d+)?k?", str(ice.get("bitrate") or "128k")):
            errs.append(f"market {mid}: Icecast bitrate like 128k")
        mount = str(ice.get("mount") or f"/{mid}")
        mount = mount if mount.startswith("/") else "/" + mount
        if not re.fullmatch(r"/[A-Za-z0-9._~/-]+", mount):
            errs.append(f"market {mid}: Icecast mount {mount!r}: letters, digits and . _ ~ / - only")
        key = (str(ice.get("host") or "").lower(), int(ice.get("port") or 8000), mount)
        if key in mounts:
            errs.append(f"markets {mounts[key]} and {mid} both push to {key[0]}:{key[1]}{mount}")
        mounts[key] = mid
        return errs

    @staticmethod
    def _empty_categories(m: dict, clocks: dict) -> list[str]:
        """Warn about categories this market will try to play that have no audio files."""
        from .library import Category
        cats = m.get("categories") or {}
        mix = m.get("mix") or {}
        used = {mix.get("liner_category", "liners"), mix.get("legal_id_category", "legal_ids")}
        used |= {cat for c in clocks.values() for s in c.slots for cat, _ in s.items}
        empty = []
        for name in sorted(used):
            c = cats.get(name)
            if not c or not c.get("path"):
                continue
            paths = c["path"] if isinstance(c["path"], list) else [c["path"]]
            if not Category(name, paths).files:
                empty.append(name)
        return [f"{m['id']}: no audio files yet for " + ", ".join(empty) + " (these will be skipped on air)"] if empty else []

    def save(self, user: dict | None = None, text: str | None = None) -> str:
        """Write the new config (from a dict, merged into the commented file; or raw text).
        Returns the backup path."""
        with open(self.path, encoding="utf-8") as f:
            old_text = f.read()
        if text is None:
            ry = _ry()
            tree = ry.load(old_text) or CommentedMap()
            tree = _merge_into(tree, user)
            buf = io.StringIO()
            ry.dump(tree, buf)
            text = buf.getvalue()
        self.parse(text)  # never write something we can't read back
        bdir = os.path.join(self.base_dir, ".backups")
        os.makedirs(bdir, exist_ok=True)
        backup = os.path.join(bdir, f"{os.path.basename(self.path)}.{time.strftime('%Y%m%d-%H%M%S')}")
        with open(backup, "w", encoding="utf-8") as f:
            f.write(old_text)
        olds = sorted(p for p in os.listdir(bdir) if p.startswith(os.path.basename(self.path) + "."))
        for p in olds[:-30]:
            try:
                os.remove(os.path.join(bdir, p))
            except OSError:
                pass
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, self.path)
        return backup
