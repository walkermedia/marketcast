"""Several radio networks in one installation.

Each network runs its own Engine (its own feed, cue inputs, clocks and markets) in its
own thread. They share the decoded-audio cache, the web server and the user accounts.
The Station looks like one engine to the HTTP API: status, health, cues and live
config apply are routed to the right network.
"""
from __future__ import annotations

import logging
import threading
import time

from .audio import AudioCache
from .engine import Engine
from .triggers import Cue

log = logging.getLogger(__name__)


class Station:
    def __init__(self, cfgs: list[dict]):
        if not cfgs:
            raise ValueError("no networks to run")
        c = cfgs[0]["cache"]
        self.cache = AudioCache(c["budget_mb"], c["workers"], c.get("normalize_lufs"))
        self.engines = [Engine(cfg, cache=self.cache) for cfg in cfgs]
        self.by_net = {e.network: e for e in self.engines}
        self.cfg = cfgs[0]  # shared keys (http, hls, media_root, data_dir, _path...) are the same in every network
        self.stop = threading.Event()
        self.restart_requested = False
        self.started = time.time()
        self._threads: list[threading.Thread] = []

    # ------------------------------------------------------------ what the API uses
    @property
    def multi(self) -> bool:
        return len(self.engines) > 1 or self.engines[0].network != "main"

    @property
    def markets(self):
        return [m for e in self.engines for m in e.markets]

    @property
    def config_generation(self) -> int:
        return sum(e.config_generation for e in self.engines)

    def engine_for_market(self, market_id: str) -> Engine:
        for e in self.engines:
            if market_id in e.by_id:
                return e
        raise KeyError(f"unknown markets: [{market_id!r}]")

    def inject(self, cue: Cue, market_ids: list[str] | None = None, network: str | None = None) -> None:
        """Queue a cue: for these markets (whatever network they're on), for one network, or for all."""
        if market_ids:
            groups: dict[str, list[str]] = {}
            unknown = []
            for mid in market_ids:
                try:
                    groups.setdefault(self.engine_for_market(mid).network, []).append(mid)
                except KeyError:
                    unknown.append(mid)
            if unknown:
                raise KeyError(f"unknown markets: {unknown}")
            for nid, ids in groups.items():
                self.by_net[nid].inject(cue, ids)
            return
        if network:
            if network not in self.by_net:
                raise KeyError(f"unknown network {network!r}")
            self.by_net[network].inject(cue, None)
            return
        for e in self.engines:
            e.inject(cue, None)

    def apply_config(self, cfgs: list[dict], timeout: float = 5.0) -> None:
        new = {c["_network"]["id"]: c for c in cfgs}
        if set(new) != set(self.by_net):
            raise RuntimeError("networks were added or removed: restart to apply")
        for nid, e in self.by_net.items():
            e.apply_config(new[nid], timeout)

    def request_restart(self) -> None:
        log.warning("restart requested from the web UI")
        self.restart_requested = True
        self.stop.set()

    def status(self) -> dict:
        nets = [e.status() for e in self.engines]
        markets = []
        for e, st in zip(self.engines, nets):
            for m in st.pop("market_status"):
                markets.append({**m, "network": e.network, "network_name": e.network_name})
        first = nets[0]
        return {
            "uptime_s": int(time.time() - self.started),
            "markets": len(markets),
            "mix_load_pct": round(sum(n["mix_load_pct"] for n in nets), 1),
            "late_resyncs": sum(n["late_resyncs"] for n in nets),
            "cache": self.cache.stats(),
            "multi": self.multi,
            "networks": nets,
            "market_status": markets,
            # the first network's inputs at the top level, as single-network clients expect
            "source": first["source"], "gpio": first["gpio"], "udp": first["udp"],
        }

    def healthy(self) -> tuple[bool, list[str]]:
        problems = []
        for e in self.engines:
            _, p = e.healthy()
            problems += [f"{e.network_name}: {x}" for x in p] if self.multi else p
        return not problems, problems

    # ------------------------------------------------------------ running
    def run(self) -> None:
        log.info("station: %d network(s): %s", len(self.engines),
                 ", ".join(f"{e.network_name} ({len(e.markets)} markets)" for e in self.engines))
        for e in self.engines:
            t = threading.Thread(target=self._run_engine, args=(e,), daemon=True, name=f"net-{e.network}")
            t.start()
            self._threads.append(t)
        while not self.stop.wait(1.0):
            if not any(t.is_alive() for t in self._threads):
                break
        for e in self.engines:
            e.stop.set()
        for t in self._threads:
            t.join(15)

    def _run_engine(self, e: Engine) -> None:
        try:
            e.run()
        except Exception:  # noqa: BLE001 - one network failing must not take the others down silently
            log.exception("network %s stopped with an error; restarting the whole station", e.network)
            self.request_restart()
