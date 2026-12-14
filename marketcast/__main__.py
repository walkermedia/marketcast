"""python -m marketcast --config config/station.yaml [--markets kabc,kxyz]
python -m marketcast users list|add|passwd|role|remove|signout ...   (web UI accounts)"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys

from .api import start_http
from .config import load_config, load_networks
from .station import Station
from .privs import drop_root


EXAMPLE_CONFIG = os.environ.get("EXAMPLE_CONFIG", "/app/station.example.yaml")


def seed_config(path: str) -> None:
    """First start with an empty config folder: copy in the example so the web UI comes up."""
    if os.path.exists(path) or not os.path.exists(EXAMPLE_CONFIG):
        return
    log = logging.getLogger("marketcast")
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(EXAMPLE_CONFIG, "rb") as src, open(path + ".tmp", "wb") as dst:
            dst.write(src.read())
        os.replace(path + ".tmp", path)
        log.warning("No config found: created %s from the example. Set it up in the web UI.", path)
    except OSError as e:
        log.error("No config at %s and couldn't create one (%s). Is the config folder writable by uid %s?",
                  path, e, os.getuid() if hasattr(os, "getuid") else "?")


def users_main(argv: list[str]) -> int:
    import getpass

    from .auth import ROLES, AuthError, UserStore
    ap = argparse.ArgumentParser(prog="marketcast users", description="Manage web UI accounts")
    ap.add_argument("--config", "-c", default=os.environ.get("CONFIG", "/config/station.yaml"))
    ap.add_argument("--data-dir", help="where users.json lives (default: data_dir from the config)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    for name in ("add", "passwd"):
        p = sub.add_parser(name)
        p.add_argument("username")
        if name == "add":
            p.add_argument("--role", choices=ROLES, default="viewer")
        p.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    p = sub.add_parser("role")
    p.add_argument("username")
    p.add_argument("role", choices=ROLES)
    for name in ("remove", "signout"):
        sub.add_parser(name).add_argument("username")
    args = ap.parse_args(argv)

    data_dir = args.data_dir or os.environ.get("DATA_DIR") or load_config(args.config)["data_dir"]
    store = UserStore(os.path.join(data_dir, "users.json"))

    def password() -> str:
        if args.password_stdin:
            return sys.stdin.readline().rstrip("\r\n")
        pw = getpass.getpass("Password: ")
        if pw != getpass.getpass("Again: "):
            raise AuthError("passwords don't match")
        return pw

    try:
        if args.cmd == "list":
            for u in store.list():
                print(f"{u['username']:24s} {u['role']}")
        elif args.cmd == "add":
            store.add(args.username, password(), args.role)
            print(f"added {args.username} ({args.role})")
        elif args.cmd == "passwd":
            store.update(args.username, password=password())
            print(f"password changed for {args.username}; their sessions are signed out")
        elif args.cmd == "role":
            store.update(args.username, role=args.role)
            print(f"{args.username} is now {args.role}")
        elif args.cmd == "remove":
            store.remove(args.username)
            print(f"removed {args.username}")
        elif args.cmd == "signout":
            store.revoke(args.username)
            print(f"signed {args.username} out everywhere")
    except AuthError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    drop_root()   # in the container: fix folder ownership, then stop being root
    if argv[:1] == ["users"]:
        return users_main(argv[1:])
    ap = argparse.ArgumentParser(prog="marketcast", description="Multi-market radio automation splitter")
    ap.add_argument("--config", "-c", default=os.environ.get("CONFIG", "/config/station.yaml"))
    ap.add_argument("--markets", help="comma-separated subset of market ids to run (sharding)")
    ap.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    ap.add_argument("--check", action="store_true", help="validate config and media, then exit")
    args = ap.parse_args(argv)

    logging.getLogger().setLevel(args.log_level.upper())
    only = [m.strip() for m in args.markets.split(",")] if args.markets else None
    seed_config(args.config)
    if not os.path.exists(args.config):
        logging.getLogger("marketcast").error("can't start without %s (see the error above)", args.config)
        return 2
    cfgs = load_networks(args.config, only)
    cfg = cfgs[0]
    engine = Station(cfgs)

    if args.check:
        bad = 0
        for m in engine.markets:
            counts = {k: len(c.files) for k, c in m.categories.items()}
            missing = [k for k in ("legal_ids",) if not counts.get(k)]
            print(f"{m.id:12s} tz={m.tz.key:22s} {counts}" + (f"  MISSING: {missing}" if missing else ""))
            bad += bool(missing)
        return 1 if bad else 0

    def _stop(*_):
        engine.stop.set()
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    srv = start_http(engine, cfg)
    engine.run()
    srv.shutdown()
    srv.server_close()
    if engine.restart_requested:
        logging.getLogger("marketcast").warning("restarting")
        os.execv(sys.executable, [sys.executable, "-m", "marketcast", *sys.argv[1:]])
    return 0


if __name__ == "__main__":
    sys.exit(main())
