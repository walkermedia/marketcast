"""Container start-up as root: take ownership of the mounted folders, then drop to the
unprivileged marketcast user before anything else runs.

Bind-mounted host folders are often created by Docker itself (owned by root) or copied
in by someone else, and people deploying from Portainer may have no shell on the host to
fix that. So the image starts as root, makes the folders it was given usable by
MARKETCAST_UID (default 10001), and then gives root up for good. Outside a container, or
when started as a non-root user (e.g. compose `user:`), this does nothing.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger("marketcast")


def _folders() -> list[tuple[str, bool]]:
    """(path, always_walk). Media can be big and is mostly read-only to us: only walk it
    when its top folder isn't ours yet (first start, or a folder replaced on the host)."""
    cfg_dir = os.path.dirname(os.path.abspath(os.environ.get("CONFIG", "/config/station.yaml")))
    return [(cfg_dir, True),
            (os.environ.get("DATA_DIR") or "/data", True),
            (os.environ.get("HLS_DIR") or "/hls", True),
            (os.environ.get("MEDIA_ROOT") or "/media", False)]


def _take(path: str, uid: int, gid: int, always_walk: bool) -> tuple[int, int]:
    """chown everything under path that isn't uid:gid. Returns (changed, failed)."""
    changed = failed = 0
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return 0, 0
    if not always_walk and (st.st_uid, st.st_gid) == (uid, gid):
        return 0, 0
    def items():
        yield path
        for root, dirs, files in os.walk(path):
            for n in dirs + files:
                yield os.path.join(root, n)
    for p in items():
        try:
            s = os.lstat(p)
            if (s.st_uid, s.st_gid) != (uid, gid):
                os.lchown(p, uid, gid)
                changed += 1
        except OSError:
            failed += 1
    return changed, failed


def drop_root() -> None:
    if not hasattr(os, "geteuid") or os.geteuid() != 0 or os.environ.get("MARKETCAST_STAY_ROOT"):
        return
    uid = int(os.environ.get("MARKETCAST_UID", "10001"))
    gid = int(os.environ.get("MARKETCAST_GID", str(uid)))
    for path, always in _folders():
        changed, failed = _take(path, uid, gid, always)
        if changed:
            log.warning("took ownership of %d item(s) in %s for uid %d", changed, path, uid)
        if failed:
            log.error("couldn't change the owner of %d item(s) in %s. If the host uses SELinux, run "
                      "on the host: chcon -Rt container_file_t <that folder>. A network share may "
                      "need its own permissions set for uid %d.", failed, path, uid)
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    os.environ["HOME"] = "/tmp"
    os.umask(0o022)
