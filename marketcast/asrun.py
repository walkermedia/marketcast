"""As-run log: one CSV per market per local day, written off the real-time thread.

<data_dir>/asrun/<market>/YYYY-MM-DD.csv
  local_time,event,kind,file,detail
"""
from __future__ import annotations

import csv
import logging
import os
import queue
import threading

log = logging.getLogger(__name__)


class AsRunLogger:
    def __init__(self, root: str):
        self.root = root
        self.q: queue.Queue = queue.Queue(maxsize=10000)
        threading.Thread(target=self._run, daemon=True, name="asrun").start()

    def log(self, market_id, local_dt, event, kind, path, detail) -> None:
        try:
            self.q.put_nowait((market_id, local_dt, event, kind, path, detail))
        except queue.Full:
            pass

    def _run(self) -> None:
        while True:
            market_id, dt, event, kind, path, detail = self.q.get()
            try:
                d = os.path.join(self.root, market_id)
                os.makedirs(d, exist_ok=True)
                fn = os.path.join(d, f"{dt:%Y-%m-%d}.csv")
                new = not os.path.exists(fn)
                with open(fn, "a", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    if new:
                        w.writerow(["local_time", "event", "kind", "file", "detail"])
                    w.writerow([dt.isoformat(timespec="milliseconds"), event, kind, path, detail])
            except OSError as e:
                log.error("as-run write failed: %s", e)
