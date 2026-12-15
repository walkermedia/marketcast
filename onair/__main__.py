"""python -m onair                     run the station (web UI on ONAIR_HTTP_PORT, default 8090)
python -m onair users list|add|passwd|role|remove|signout ...   (web UI accounts)

Folders come from the environment: MUSIC_DIR (/music), DATA_DIR (/data), LOGS_DIR (/logs)."""
from __future__ import annotations

import logging
import os
import signal
import sys


def _drop_root() -> None:
    """In the container: own the data and logs folders, then stop being root (as marketcast does).
    The music folder is only read, and its owner is never changed: it just has to be readable."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0 or os.environ.get("ONAIR_STAY_ROOT"):
        return
    from marketcast.privs import _take
    uid = int(os.environ.get("ONAIR_UID", "10001"))
    gid = int(os.environ.get("ONAIR_GID", str(uid)))
    log = logging.getLogger("onair")
    for path, always in ((os.environ.get("DATA_DIR", "/data"), True), (os.environ.get("LOGS_DIR", "/logs"), False)):
        if not os.path.isdir(path):
            continue
        changed, failed = _take(path, uid, gid, always)
        if changed:
            log.warning("took ownership of %d item(s) in %s for uid %d", changed, path, uid)
        if failed:
            log.error("couldn't change the owner of %d item(s) in %s", failed, path)
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    os.environ["HOME"] = "/tmp"


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    _drop_root()
    data_dir = os.environ.get("DATA_DIR", "/data")
    if argv[:1] == ["users"]:
        from marketcast.__main__ import users_main
        return users_main(["--data-dir", data_dir, *argv[1:]])
    from .api import start_http
    from .station import Station
    st = Station(data_dir, os.environ.get("MUSIC_DIR", "/music"), os.environ.get("LOGS_DIR"))

    def _stop(*_):
        st.stop.set()
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    srv = start_http(st, os.environ.get("ONAIR_HTTP_HOST", "0.0.0.0"), int(os.environ.get("ONAIR_HTTP_PORT", "8090")))
    st.run()
    srv.shutdown()
    srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
