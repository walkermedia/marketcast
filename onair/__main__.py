"""python -m onair                     run the station (web UI on ONAIR_HTTP_PORT, default 8090)
python -m onair users list|add|passwd|role|remove|signout ...   (web UI accounts)

Folders come from the environment: MUSIC_DIR (/music), DATA_DIR (/data), LOGS_DIR (/logs)."""
from __future__ import annotations

import logging
import os
import signal
import sys


def _run_as(music: str) -> tuple[int, int, bool]:
    """Who to run as: ONAIR_UID/ONAIR_GID if set; otherwise the owner of the music folder (so files
    copied in by that person and files uploaded in the browser share one owner); otherwise 10001.
    The third value says whether the music folder should be taken over (it belongs to root)."""
    env_uid, env_gid = os.environ.get("ONAIR_UID", "").strip(), os.environ.get("ONAIR_GID", "").strip()
    try:
        s = os.stat(music)
        owner = (s.st_uid, s.st_gid) if s.st_uid != 0 else None
    except OSError:
        owner = None
    if env_uid:
        uid = int(env_uid)
        return uid, int(env_gid or uid), owner is None
    if owner:
        return owner[0], int(env_gid or owner[1]), False
    return 10001, int(env_gid or 10001), True


def _drop_root() -> None:
    """In the container: own the data and logs folders, then stop being root (as marketcast does).
    The music folder is left alone if a person owns it (onair runs as them); a root-owned one,
    as Docker or sudo mkdir make it, is taken over so uploads can be saved there."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0 or os.environ.get("ONAIR_STAY_ROOT"):
        return
    from marketcast.privs import _take
    music = os.environ.get("MUSIC_DIR", "/music")
    uid, gid, take_music = _run_as(music)
    log = logging.getLogger("onair")
    log.info("running as uid %d gid %d", uid, gid)
    dirs = [(os.environ.get("DATA_DIR", "/data"), True), (os.environ.get("LOGS_DIR", "/logs"), False)]
    if take_music:
        dirs.append((music, False))
    for path, always in dirs:
        if not os.path.isdir(path):
            continue
        changed, failed = _take(path, uid, gid, always)
        if changed:
            log.warning("took ownership of %d item(s) in %s for uid %d", changed, path, uid)
        if failed:
            log.log(logging.WARNING if path == music else logging.ERROR,
                    "couldn't change the owner of %d item(s) in %s%s", failed, path,
                    " (mounted read-only? uploads need it writable)" if path == music else "")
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
