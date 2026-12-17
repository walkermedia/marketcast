"""The real-time loop: one network decode -> N market mixes -> N HLS encoders."""
from __future__ import annotations

import logging
import os
import queue
import threading
import time
from datetime import datetime, timezone

import numpy as np

from .asrun import AsRunLogger
from .audio import CH, SR, AudioCache
from .gpio import LwrpGpio
from .udpcues import UdpCues
from .market import Market
from .output import MarketOutputs, normalize_icecast_server
from .source import PcmBuffer, make_source
from .triggers import Cue, TriggerParser

log = logging.getLogger(__name__)


class Engine:
    def __init__(self, cfg: dict, cache: AudioCache | None = None):
        self.cfg = cfg
        net = cfg.get("_network") or {"id": "main", "name": "main"}
        self.network, self.network_name = net["id"], net["name"]
        e = cfg["engine"]
        self.block = int(SR * e["block_ms"] / 1000)
        self.lookahead = float(e.get("prefetch_lookahead_s", 180))
        c = cfg["cache"]
        self.cache = cache or AudioCache(c["budget_mb"], c["workers"], c.get("normalize_lufs"))
        data_dir = cfg["data_dir"]
        state_dir = os.path.join(data_dir, "state")
        os.makedirs(state_dir, exist_ok=True)
        self.asrun = AsRunLogger(os.path.join(data_dir, "asrun"))
        self.parser = TriggerParser(cfg["triggers"])
        self.buffer = PcmBuffer(e["prebuffer_s"], e["max_buffer_s"])
        self.source = make_source(cfg["source"], self.parser, self.buffer, e.get("cue_offset_ms", 0))
        g = cfg.get("gpio") or {}
        self.gpio = LwrpGpio(g, self.source.emit_now) if g.get("host") else None
        u = cfg.get("udp") or {}
        self.udp = UdpCues(u, self.source.emit_now) if u.get("port") else None
        self.expect_rejoin = self._feed_sends_rejoin(cfg)
        sends_id = self._feed_sends_legal_id(cfg)
        for m in cfg["markets"]:
            m["expect_rejoin"] = self.expect_rejoin
            m["expect_legal_id"] = sends_id
        self.markets = [Market(m, self.cache, self.asrun, state_dir) for m in cfg["markets"]]
        if not self.expect_rejoin:
            for m in self.markets:
                missing = m.slots_without_length()
                if missing:
                    log.warning("[%s] feed sends no rejoin, and these clock breaks have no duration_s "
                                "(and no default_break_s): %s", m.id, ", ".join(missing))
        self.by_id = {m.id: m for m in self.markets}
        self.outputs = {m.id: MarketOutputs(m.id, cfg["output_dir"], cfg["hls"], self.block, self._meta_for(m),
                                            self.output_spec(m.cfg))
                        for m in self.markets}
        self._inject: queue.Queue = queue.Queue()
        self._reconfig: queue.Queue = queue.Queue()
        self.restart_requested = False
        self.config_generation = 0
        self.stop = threading.Event()
        self.started = time.time()
        self.blocks = 0
        self.late_blocks = 0
        self.load_avg = 0.0  # fraction of the real-time budget the mix uses

    @staticmethod
    def output_spec(mcfg: dict) -> dict:
        """Which outputs a market feeds: {"hls": bool, "icecast": settings or None}."""
        kinds = mcfg.get("outputs") or ["hls"]
        kinds = [kinds] if isinstance(kinds, str) else kinds
        ice = None
        if "icecast" in kinds:
            name = mcfg.get("name") or mcfg["id"]
            ice = {k: (v.replace("{name}", name) if isinstance(v, str) else v)
                   for k, v in (mcfg.get("icecast") or {}).items()}
            try:
                ice = normalize_icecast_server(ice)
            except ValueError:
                pass  # reported by config validation; connecting will show the error too
        return {"hls": "hls" in kinds, "icecast": ice}

    def _meta_for(self, m: Market):
        if not self.cfg["hls"].get("metadata", True):
            return None
        return lambda: m.now_playing(getattr(self.source, "last_song", None),
                                     getattr(self.source, "last_song_at", 0.0))

    def apply_config(self, new_cfg: dict, timeout: float = 5.0) -> None:
        """Thread-safe live apply (from the HTTP thread): runs between two audio blocks."""
        import threading as _t
        done = {"event": _t.Event()}
        self._reconfig.put((new_cfg, done))
        if not done["event"].wait(timeout):
            raise TimeoutError("engine did not apply the config in time")
        if "error" in done:
            raise RuntimeError(done["error"])

    def _apply_config(self, new_cfg: dict) -> None:
        self.network_name = (new_cfg.get("_network") or {}).get("name", self.network_name)
        by_id = {m["id"]: m for m in new_cfg["markets"]}
        new_cfg["markets"] = [by_id[m.id] for m in self.markets if m.id in by_id]
        rejoin = self._feed_sends_rejoin(new_cfg)
        sends_id = self._feed_sends_legal_id(new_cfg)
        for m in self.markets:
            mcfg = by_id.get(m.id)
            if mcfg is None:
                continue
            mcfg["expect_rejoin"] = rejoin
            mcfg["expect_legal_id"] = sends_id
            m.configure(mcfg)
            self.outputs[m.id].reconfigure(self.output_spec(mcfg))
            m.rescan()
            m.prefetch(datetime.now(timezone.utc), self.lookahead)
        self.parser.rules = TriggerParser(new_cfg["triggers"]).rules  # atomic swap
        if self.udp and (new_cfg.get("udp") or {}).get("port"):
            self.udp.set_rules(new_cfg["udp"])  # map / allow list / debounce; the port needs a restart
        keep = {k: self.cfg[k] for k in self.cfg if k.startswith("_")}
        self.cfg = {**new_cfg, **keep}
        self.expect_rejoin = rejoin
        self.config_generation += 1
        log.info("configuration applied live (generation %d)", self.config_generation)

    def request_restart(self) -> None:
        log.warning("restart requested from the web UI")
        self.restart_requested = True
        self.stop.set()

    @staticmethod
    def _feed_actions(cfg: dict) -> set:
        """Every action this feed's trigger maps can produce."""
        g = cfg.get("gpio") or {}
        u = cfg.get("udp") or {}
        rules = (g.get("map", []) if g.get("host") else []) + (u.get("map", []) if u.get("port") else [])
        if cfg["source"].get("type", "icecast") == "icecast":
            rules = rules + list(cfg.get("triggers") or [])
        return {r.get("action") for r in rules}

    @staticmethod
    def _feed_sends_legal_id(cfg: dict) -> bool:
        """Does the feed fire its own legal IDs? `engine.legal_id_from_trigger` overrides the guess."""
        v = cfg["engine"].get("legal_id_from_trigger")
        if v is not None:
            return bool(v)
        return "legal_id" in Engine._feed_actions(cfg)

    @staticmethod
    def _feed_sends_rejoin(cfg: dict) -> bool:
        """Does this feed ever end its own breaks? `engine.expect_rejoin` overrides the guess."""
        if cfg["engine"].get("expect_rejoin") is not None:
            return bool(cfg["engine"]["expect_rejoin"])
        ends = {"break_end", "break_toggle"}
        g = cfg.get("gpio") or {}
        u = cfg.get("udp") or {}
        if g.get("host") or u.get("port"):
            # relay-style cues: what the GPIO and/or UDP maps can do
            return any(r.get("action") in ends
                       for r in (g.get("map", []) if g.get("host") else []) + (u.get("map", []) if u.get("port") else []))
        if cfg["source"].get("type", "icecast") == "icecast":
            return any(r.get("action") in ends for r in cfg["triggers"])
        return False

    def inject(self, cue: Cue, market_ids: list[str] | None = None) -> None:
        """Thread-safe: queue a cue (from the HTTP API) for the next block."""
        if market_ids:
            unknown = [m for m in market_ids if m not in self.by_id]
            if unknown:
                raise KeyError(f"unknown markets: {unknown}")
        self._inject.put((cue, market_ids))

    def _apply(self, cue: Cue, market_ids, now) -> None:
        targets = [self.by_id[i] for i in market_ids] if market_ids else self.markets
        for m in targets:
            m.cue(cue, now)

    def run(self) -> None:
        log.info("engine %s: %d markets, block %d ms", self.network_name, len(self.markets), self.block * 1000 // SR)
        self.source.start()
        if self.gpio:
            self.gpio.start()
        if self.udp:
            self.udp.start()
        for o in self.outputs.values():
            o.start()
        now = datetime.now(timezone.utc)
        for m in self.markets:
            m.prefetch(now, self.lookahead)

        n = self.block
        period = n / SR
        silence = np.zeros((n, CH), np.float32)
        next_t = time.monotonic()
        last_tick = last_prefetch = last_save = 0.0
        while not self.stop.is_set():
            delay = next_t - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            elif delay < -1.0:
                log.warning("engine fell %.1fs behind real time; resyncing", -delay)
                self.late_blocks += 1
                next_t = time.monotonic()
            next_t += period
            t0 = time.perf_counter()
            now = datetime.now(timezone.utc)

            while True:
                try:
                    new_cfg, done = self._reconfig.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._apply_config(new_cfg)
                    done["ok"] = True
                except Exception as e:  # noqa: BLE001
                    log.exception("live config apply failed")
                    done["error"] = str(e)
                done["event"].set()

            while True:
                try:
                    cue, ids = self._inject.get_nowait()
                except queue.Empty:
                    break
                self._apply(cue, ids, now)

            net, start, used = self.buffer.read(n)
            ok = net is not None
            events = self.buffer.pop_events(start + used) if ok else []
            if not ok:
                net = silence

            # Render in segments so each cue lands on its exact sample.
            parts: dict[str, list[np.ndarray]] = {m.id: [] for m in self.markets}
            cursor = 0
            for pos, cue in events:
                off = min(max(pos - start, cursor), n)
                if off > cursor:
                    seg = net[cursor:off]
                    for m in self.markets:
                        m.now = now
                        parts[m.id].append(m.render(seg, ok))
                    cursor = off
                self._apply(cue, None, now)
            if cursor < n:
                seg = net[cursor:]
                for m in self.markets:
                    m.now = now
                    parts[m.id].append(m.render(seg, ok))

            for m in self.markets:
                p = parts[m.id]
                out = p[0] if len(p) == 1 else np.concatenate(p)
                self.outputs[m.id].write((out * 32767.0).astype("<i2").tobytes())

            mono = time.monotonic()
            if mono - last_tick >= 1.0:
                last_tick = mono
                for m in self.markets:
                    m.tick(now)
            if mono - last_prefetch >= 10.0:
                last_prefetch = mono
                for m in self.markets:
                    m.prefetch(now, self.lookahead)
            if mono - last_save >= 60.0:
                if last_save:
                    for m in self.markets:
                        m.rescan()
                    self.save_state()
                last_save = mono

            self.blocks += 1
            self.load_avg = 0.98 * self.load_avg + 0.02 * ((time.perf_counter() - t0) / period)

        self.shutdown()

    def save_state(self) -> None:
        for m in self.markets:
            try:
                m.save_state()
            except OSError as e:
                log.error("[%s] state save failed: %s", m.id, e)

    def shutdown(self) -> None:
        log.info("engine stopping")
        self.source.stop.set()
        if self.gpio:
            self.gpio.stop.set()
        if self.udp:
            self.udp.stop.set()
        self.save_state()
        for o in self.outputs.values():
            o.close()

    def status(self) -> dict:
        return {
            "network": self.network, "network_name": self.network_name,
            "uptime_s": int(time.time() - self.started),
            "markets": len(self.markets),
            "mix_load_pct": round(self.load_avg * 100, 1),
            "late_resyncs": self.late_blocks,
            "source": self.source.status(),
            "gpio": self.gpio.status() if self.gpio else None,
            "udp": self.udp.status() if self.udp else None,
            "cache": self.cache.stats(),
            "market_status": [dict(m.status(), encoder=self.outputs[m.id].status()) for m in self.markets],
        }

    def healthy(self) -> tuple[bool, list[str]]:
        problems = []
        if not self.buffer.running:
            problems.append("network feed not playing")
        if self.gpio and not self.gpio.connected:
            problems.append("GPIO node not connected (relay cues will be missed)")
        if self.udp and not self.udp.listening:
            problems.append(f"UDP cues not listening ({self.udp.last_error or 'starting'})")
        dead = [f"{mid} {kind}" for mid, o in self.outputs.items() for kind in o.down()]
        if dead:
            problems.append(f"outputs down: {', '.join(dead)}")
        return not problems, problems
