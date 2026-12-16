"""Wires the pieces together and keeps the next days' logs ready."""
from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
import urllib.request
from zoneinfo import ZoneInfo

from .db import DB
from .gselector import Importer, rematch
from .icecast import IcecastOut
from .library import Library
from .livewire import Output
from .logs import LogStore
from .monitor import Monitor
from .player import Player
from .processing import Processor
from .scheduler import Scheduler

log = logging.getLogger("onair")


class Station:
    def __init__(self, data_dir: str, music_dir: str, logs_dir: str | None = None):
        self.data_dir = data_dir
        self.db = DB(os.path.join(data_dir, "onair.db"))
        s = self.db.settings()
        if logs_dir and s["gselector"].get("folder") == "/logs" and logs_dir != "/logs":
            self.db.save_settings({"gselector": {"folder": logs_dir}})
        self.tz = ZoneInfo(s.get("timezone") or "UTC")
        self.library = Library(self.db, music_dir)
        self.logs = LogStore(self.db, self.tz)
        self.scheduler = Scheduler(self.db, self.logs)
        self.importer = Importer(self.db, self.logs)
        self.logs.ensure_day = self.ensure_day
        self.library.on_change = lambda: rematch(self.db, self.logs)
        self.player = Player(self.db, self.logs, self.library, on_cue=self.fire_cue)
        self.monitor = Monitor()
        self.output: Output | None = None
        self.icecast: IcecastOut | None = None
        self.stop = threading.Event()
        self.restart_requested = False
        self._day_lock = threading.Lock()
        self.started = time.time()

    # ------------------------------------------------------------ days
    def ensure_day(self, day: str) -> None:
        """Make sure `day` has a log: GSelector's from the drop folder, else one from the scheduler."""
        with self._day_lock:
            if self.logs.has_day(day) or not self.library.state.get("last_scan"):
                return                           # (wait for the first library scan: logs match against it)
            today = self.logs.today()
            if self.importer.try_day(day, started=day <= today):
                return
            if self.db.settings().get("fill") == "auto":
                if not self.db.one("SELECT 1 FROM songs WHERE enabled = 1 AND missing = 0 AND duration > 0"):
                    return                       # nothing to schedule yet (library still scanning)
                res = self.scheduler.generate_day(day, "scheduler (no log for the day)")
                log.info("no log for %s: scheduled %d songs from the categories", day, res.get("songs", 0))

    def housekeeping(self) -> None:
        while not self.stop.wait(2 if not self.logs.has_day(self.logs.today()) else 30):
            try:
                now = time.time()
                today = self.logs.today(now)
                tomorrow = self.logs.next_day(today)
                self.ensure_day(today)
                for d, started in ((today, True), (tomorrow, False), (self.logs.next_day(today, 2), False)):
                    if self.logs.has_day(d):
                        self.importer.try_day(d, started)
                if now - self.logs.day_start(today) >= 20 * 3600:   # from 8 pm, so a GSelector log can win
                    self.ensure_day(tomorrow)
            except Exception:  # noqa: BLE001 - keep trying
                log.exception("housekeeping")

    # ------------------------------------------------------------ cues
    def fire_cue(self, item: dict) -> None:
        action = (item.get("data") or {}).get("action") or "cue"
        for c in self.db.settings().get("cues") or []:
            if c.get("action") not in (action, "*"):
                continue
            msg = (c.get("message") or "").replace("{action}", action).replace("{title}", item.get("title") or "")
            try:
                if c.get("kind") == "udp":
                    host, _, port = (c.get("target") or "").rpartition(":")
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                        s.sendto(msg.encode(), (host, int(port)))
                else:
                    req = urllib.request.Request(c["target"], data=msg.encode() or None, method="POST",
                                                 headers={"Content-Type": "application/json"})
                    if c.get("token"):
                        req.add_header("Authorization", f"Bearer {c['token']}")
                    urllib.request.urlopen(req, timeout=5).read()
                self.player.event(f"Cue {action} sent to {c.get('target')}")
            except Exception as e:  # noqa: BLE001
                self.player.event(f"Cue {action} to {c.get('target')} failed: {e}", "warn")

    # ------------------------------------------------------------ output
    def start_output(self) -> None:
        cfg = dict(self.db.settings()["output"])
        cfg["name"] = self.db.settings().get("station_name")
        self.output = Output(cfg, self.player.pull, self.monitor, tap=self._tap)
        self.output.start()

    def _tap(self, block) -> None:
        ic = self.icecast
        if ic is not None:
            ic.feed(block)

    def now_playing(self) -> str | None:
        v = self.player.main
        if v is None or v not in self.player.voices:
            return None
        it = v.item or {}
        a, t = it.get("artist") or "", it.get("title") or ""
        return f"{a} - {t}" if a and t else (t or a or None)

    def apply_processing(self) -> None:
        """Processing that covers everything runs in the player; stream-only runs in the Icecast output."""
        p = self.db.settings()["processing"]
        self.player.processor = Processor(p) if p.get("on") and p.get("apply_to") == "all" else None

    def start_icecast(self) -> None:
        s = self.db.settings()
        c, p = s["icecast"], s["processing"]
        if not c.get("on") or not (c.get("host") or "").strip():
            self.icecast = None
            return
        stream_proc = p if p.get("on") and p.get("apply_to", "stream") == "stream" else None
        ic = IcecastOut(c, s.get("station_name") or "", self.now_playing, stream_proc)
        ic.start()
        self.icecast = ic

    def restart_icecast(self) -> None:
        old, self.icecast = self.icecast, None
        if old:
            old.close()
        self.start_icecast()

    def restart_output(self) -> None:
        old = self.output
        if old:
            old.close()
        self.start_output()

    # ------------------------------------------------------------ run
    def run(self) -> None:
        log.info("onair: music in %s, data in %s", self.library.root, self.data_dir)
        self.library.start()
        self.player.restore()
        threading.Thread(target=self.housekeeping, daemon=True, name="housekeeping").start()
        threading.Thread(target=self.player.run_prefetch, daemon=True, name="prefetch").start()
        threading.Thread(target=self.player.run_mixer, daemon=True, name="mixer").start()
        self.apply_processing()
        self.start_icecast()
        self.start_output()
        self.stop.wait()
        self.player.stop.set()
        if self.output:
            self.output.close()
        if self.icecast:
            self.icecast.close()
        with self.player.lock:                  # close the as-played rows cleanly
            for v in list(self.player.voices):
                v.ended_by = "stop"
                self.player._finish(v)

    def healthy(self) -> tuple[bool, list[str]]:
        problems = []
        o = self.output
        if o and o.error:
            problems.append(o.error)
        if o and o._thread and not o._thread.is_alive():
            problems.append("output stopped")
        return not problems, problems

    def settings_changed(self, before: dict, after: dict) -> list[str]:
        """Apply new settings; returns what was restarted."""
        done = []
        if json.dumps(before.get("output"), sort_keys=True) != json.dumps(after.get("output"), sort_keys=True) \
                or before.get("station_name") != after.get("station_name"):
            self.restart_output()
            done.append("output")
        changed = lambda k: json.dumps(before.get(k), sort_keys=True) != json.dumps(after.get(k), sort_keys=True)  # noqa: E731
        if changed("processing"):
            self.apply_processing()
            p = after["processing"]
            if self.icecast:                    # swap the stream's processor in place: no reconnect
                self.icecast.processor = Processor(p) if p.get("on") and p.get("apply_to") == "stream" else None
            done.append("processing")
        if changed("icecast") or before.get("station_name") != after.get("station_name"):
            self.restart_icecast()
            done.append("stream")
        if before.get("timezone") != after.get("timezone"):
            self.tz = ZoneInfo(after["timezone"])
            self.logs.tz = self.tz
            done.append("timezone")
        return done
