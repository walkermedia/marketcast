"""Diagnose an incoming Icecast/HTTP stream, step by step, in plain words.

Each step says ok / warn / fail / info, what was seen, and (when something is wrong)
what to do about it. The steps stop at the first failure that makes the rest
meaningless. Nothing here cues or plays anything.

  1. URL          is it a usable stream address (scheme, host, port, mount)?
  2. Address      name lookup, and whether the address is private (LAN/VPN only)
  3. Route        which way this container sends it; does a Docker network hide it?
  4. Connect      TCP connect; on a timeout, probe other ports to tell "machine
                  unreachable" from "port blocked"
  5. Secure       TLS handshake and certificate (https only)
  6. Request      HTTP status with sign-in, redirects, the server's headers; spots
                  web pages, playlists (.m3u/.pls) and HLS (.m3u8) given as the URL
  7. Audio        a few seconds of data: rate vs the advertised bitrate, metadata
  8. Decode       ffmpeg decodes what arrived: codec, sample rate, channels
"""
from __future__ import annotations

import base64
import concurrent.futures as cf
import ipaddress
import os
import re
import socket
import ssl
import struct
import subprocess
import time
import urllib.parse

from .audio import FFMPEG
from .source import redact_url, split_credentials
from .triggers import decode_icy, parse_icy_metadata

_FMT = {"audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/aac": "aac", "audio/aacp": "aac", "audio/x-aac": "aac",
        "application/ogg": "ogg", "audio/ogg": "ogg", "audio/flac": "flac"}
_PLAYLIST = ("audio/x-mpegurl", "audio/mpegurl", "audio/x-scpls", "application/pls+xml", "application/x-mpegurl")
_HLS = ("application/vnd.apple.mpegurl", "application/x-mpegurl")


class _Report:
    def __init__(self):
        self.steps: list[dict] = []

    def add(self, name, status, detail, hint=None):
        self.steps.append({"step": name, "status": status, "detail": detail, **({"hint": hint} if hint else {})})
        return status != "fail"


def _routes():
    """(network, gateway, interface) for each route this container has (Linux only)."""
    out = []
    try:
        lines = open("/proc/net/route").read().splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        f = line.split()
        ip = lambda h: ipaddress.ip_address(struct.pack("<L", int(h, 16)))  # noqa: E731
        out.append((ipaddress.ip_network(f"{ip(f[1])}/{ip(f[7])}", strict=False), str(ip(f[2])), f[0]))
    return out


def _probe(host, port, timeout):
    try:
        socket.create_connection((host, port), timeout).close()
        return "open"
    except ConnectionRefusedError:
        return "refused"
    except (TimeoutError, socket.timeout):
        return "timeout"
    except OSError as e:
        return f"error: {e.strerror or e}"


def diagnose_stream(url: str, username: str | None = None, password: str | None = None,
                    timeout: float = 8.0, listen_s: float = 4.0) -> dict:
    r = _Report()
    try:
        _run(r, url.strip(), username, password, timeout, listen_s)
    except Exception as e:  # noqa: BLE001 - a diagnosis must always come back
        r.add("Unexpected error", "fail", f"{type(e).__name__}: {e}")
    worst = "fail" if any(s["status"] == "fail" for s in r.steps) else \
        "warn" if any(s["status"] == "warn" for s in r.steps) else "ok"
    last = next((s for s in reversed(r.steps) if s["status"] == worst), None) if worst != "ok" else None
    summary = ("The stream works: marketcast can connect, sign in, receive and decode it." if worst == "ok"
               else f"{'Stops at' if worst == 'fail' else 'Works, but check'}: {last['step']}: {last['detail']}")
    return {"url": redact_url(url), "result": worst, "summary": summary, "steps": r.steps}


def _run(r: _Report, url: str, username, password, timeout, listen_s):
    # 1. URL ------------------------------------------------------------------
    if "://" not in url:
        r.add("URL", "fail", f"{url!r} has no http:// or https:// in front",
              f"Use http://{url}" if url else "Enter the stream's address")
        return
    clean, user, pw = split_credentials(url)
    if user is not None:
        username, password = user, pw
    u = urllib.parse.urlsplit(clean)
    if u.scheme not in ("http", "https", "icy"):
        r.add("URL", "fail", f"it starts with {u.scheme}://, which isn't an Icecast stream",
              "Icecast streams start with http:// or https://. For other kinds use Source: Other (ffmpeg).")
        return
    try:
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        r.add("URL", "fail", "the port isn't a number between 1 and 65535")
        return
    host = u.hostname
    if not host:
        r.add("URL", "fail", "there's no server name or IP address in it")
        return
    mount = u.path or "/"
    detail = f"server {host}, port {port}, mount {mount}" + (", with sign-in" if username else "")
    if mount in ("", "/"):
        r.add("URL", "warn", detail, "There's no mount (like /channelq) in the URL. Most Icecast servers need one; "
              "without it you usually get the server's web page instead of audio.")
    else:
        r.add("URL", "ok", detail)
    path = mount + (f"?{u.query}" if u.query else "")

    # 2. Address --------------------------------------------------------------
    try:
        addr = ipaddress.ip_address(host.strip("[]"))
        addrs = [str(addr)]
        r.add("Address", "info", f"{host} is an IP address (no name lookup needed)")
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as e:
            r.add("Address", "fail", f"the name {host!r} can't be looked up ({e.strerror or e})",
                  "Check the spelling. If the name is right, this container can't reach a DNS server "
                  "that knows it (a name only your office DNS knows needs that DNS server).")
            return
        addrs = list(dict.fromkeys(i[4][0] for i in infos))
        r.add("Address", "ok", f"{host} is {', '.join(addrs[:4])}")
        addr = ipaddress.ip_address(addrs[0])
    if addr.is_loopback:
        r.add("Address", "warn", f"{addr} is this machine itself (loopback)",
              "Inside a container, 127.0.0.1 is the container, not the server it runs on.")
    elif addr.is_private:
        r.add("Address", "info", f"{addr} is a private address: it only works inside its own network "
              "(your LAN, a VPN or a private link), never across the internet",
              "If the stream comes from outside your building (like a network provider), ask them for its "
              "public address, or for how your site is meant to reach this one (VPN, private circuit).")

    # 3. Route ----------------------------------------------------------------
    routes = _routes()
    if routes:
        best = max((rt for rt in routes if addr.version == 4 and addr in rt[0]),
                   key=lambda rt: rt[0].prefixlen, default=None)
        if best is None:
            r.add("Route", "fail", f"this container has no route to {addr}",
                  "The container has no default gateway: check the stack's network settings.")
            return
        net, gw, iface = best
        if net.prefixlen > 0 and gw == "0.0.0.0":
            # Host networking: the server's own interfaces are listed (docker0, br-...), and a
            # directly attached LAN is normal; only Docker's bridges are a problem. Bridge
            # networking: the container's only network is a Docker one, so any direct match is.
            host_mode = any(i.startswith(("docker", "br-")) for _, _, i in routes)
            docker = iface.startswith(("docker", "br-", "veth")) or not host_mode
            r.add("Route", "warn" if docker else "info",
                  f"{addr} is inside {net}, which this container treats as directly attached ({iface})",
                  "If the stream server isn't really on that network, a Docker network is using the same "
                  "addresses, and the traffic never leaves Docker. Move that Docker network to another "
                  "range (Portainer → Networks), or use host networking." if docker else None)
        else:
            r.add("Route", "ok", f"goes out through the gateway {gw} ({iface})")

    # 4. Connect --------------------------------------------------------------
    t0 = time.monotonic()
    try:
        sock = socket.create_connection((addrs[0], port), timeout=timeout)
    except ConnectionRefusedError:
        r.add("Connect", "fail", f"{addrs[0]} answered, but refused port {port}",
              "The machine is reachable but nothing is listening on that port. Check the port number, "
              "and that the stream server is running.")
        return
    except (TimeoutError, socket.timeout, OSError) as e:
        why = "no answer" if isinstance(e, (TimeoutError, socket.timeout)) else (e.strerror or str(e))
        others = [p for p in (80, 443, 22, 8000, 8080) if p != port]
        with cf.ThreadPoolExecutor(len(others)) as ex:
            res = dict(zip(others, ex.map(lambda p: _probe(addrs[0], p, 3), others)))
        alive = [p for p, s in res.items() if s in ("open", "refused")]
        if alive:
            r.add("Connect", "fail", f"{why} on port {port} after {timeout:g}s, but the machine answers on other "
                  f"ports ({', '.join(f'{p} {res[p]}' for p in alive)})",
                  f"The machine is reachable; port {port} is blocked by a firewall or isn't the stream's port. "
                  f"Ask for {port} to be opened to this server's IP address, or check the port.")
        else:
            r.add("Connect", "fail", f"{why} from {addrs[0]} on port {port} after {timeout:g}s, and none on "
                  f"ports {', '.join(map(str, others))} either",
                  "This server can't reach that machine at all: a firewall drops the traffic, there's no route "
                  "to that network, or the machine is off. "
                  + ("It's a private address, so it must be reachable from your network (VPN or private link). "
                     if addr.is_private else "")
                  + "Test from another computer on the same network; if that fails too, it's the network, "
                  "not marketcast.")
        return
    r.add("Connect", "ok", f"connected to {addrs[0]}:{port} in {(time.monotonic() - t0) * 1000:.0f} ms")

    # 5. Secure ---------------------------------------------------------------
    if u.scheme == "https":
        try:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
            cert = sock.getpeercert() or {}
            exp = cert.get("notAfter")
            r.add("Secure (https)", "ok", f"{sock.version()}, certificate valid" + (f" until {exp}" if exp else ""))
        except ssl.SSLCertVerificationError as e:
            r.add("Secure (https)", "fail", f"the server's certificate isn't trusted: {e.verify_message}",
                  "The certificate may be self-signed, expired or for another name. Ask for a valid "
                  "certificate, or use the http:// address if the server has one.")
            return
        except (ssl.SSLError, OSError) as e:
            r.add("Secure (https)", "fail", f"the secure connection failed: {getattr(e, 'reason', None) or e}",
                  "If this server doesn't do https, use http:// instead.")
            return

    # 6. Request --------------------------------------------------------------
    sock.settimeout(timeout)
    hostport = host if port == (443 if u.scheme == "https" else 80) else f"{host}:{port}"
    req = [f"GET {path} HTTP/1.0", f"Host: {hostport}", "User-Agent: marketcast/1.0", "Icy-MetaData: 1",
           "Accept: */*", "Connection: close"]
    if username:
        req.append("Authorization: Basic " + base64.b64encode(f"{username}:{password or ''}".encode()).decode())
    sock.sendall(("\r\n".join(req) + "\r\n\r\n").encode())
    f = sock.makefile("rb")
    try:
        status = f.readline(512).decode("latin-1").strip()
        headers = {}
        while True:
            line = f.readline(4096)
            if line in (b"\r\n", b"\n", b""):
                break
            k, _, v = line.decode("latin-1").partition(":")
            headers[k.strip().lower()] = v.strip()
    except (TimeoutError, socket.timeout):
        r.add("Request", "fail", f"connected, but the server sent nothing back within {timeout:g}s",
              "It may not be an Icecast/HTTP server on that port.")
        sock.close()
        return
    parts = status.split()
    code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    shown = {k: v for k, v in headers.items()
             if k in ("server", "content-type", "icy-name", "icy-br", "icy-metaint", "icy-genre", "icy-description",
                      "ice-audio-info", "icy-sr", "location", "www-authenticate")}
    if code in (301, 302, 303, 307, 308) and headers.get("location"):
        sock.close()
        nxt = urllib.parse.urljoin(clean, headers["location"])
        r.add("Request", "info", f"{status}: the stream has moved to {redact_url(nxt)}",
              "marketcast follows this on its own; you can also use the new address directly.")
        same = urllib.parse.urlsplit(nxt).hostname == host
        _run(r, nxt, username if same else None, password if same else None, timeout, listen_s)
        return
    if code == 401:
        sock.close()
        r.add("Request", "fail", "the server refused the username/password (401)" if username
              else "the server wants a username and password (401)",
              "Check the username and password with whoever runs the stream (they're case-sensitive)."
              if username else "Enter them in Username and Password on Input & cues.")
        return
    if code == 403:
        sock.close()
        r.add("Request", "fail", f"refused (403 Forbidden){': ' + headers['server'] if headers.get('server') else ''}",
              "The account may not be allowed this mount, the mount may be full (max listeners), "
              "or this server's IP isn't on the stream's allow list.")
        return
    if code == 404:
        sock.close()
        r.add("Request", "fail", f"there's no stream at {mount} on this server (404)",
              "Check the mount name: it's case-sensitive, and some servers add .mp3 or .aac at the end.")
        return
    if code != 200:
        sock.close()
        r.add("Request", "fail", f"the server answered {status[:80]!r}" if status else "the server closed the connection",
              "That doesn't look like an Icecast server, or it's refusing this request.")
        return
    ctype = headers.get("content-type", "").split(";")[0].strip().lower()
    desc = ", ".join(f"{k}: {v}" for k, v in shown.items())
    if ctype.startswith("text/html"):
        sock.close()
        r.add("Request", "fail", f"the URL is a web page, not the audio ({desc})",
              "Open it in a browser to find the stream link (usually the mount, like /channelq).")
        return
    if ctype in _HLS or path.lower().endswith(".m3u8"):
        sock.close()
        r.add("Request", "fail", "this is an HLS playlist (.m3u8), not an Icecast stream",
              "Set Source to Other (ffmpeg) for HLS. Metadata cues won't work on it; use relays, UDP or the cue API.")
        return
    if ctype in _PLAYLIST or path.lower().endswith((".m3u", ".pls")):
        body = f.read(8192).decode("latin-1", "replace")
        sock.close()
        links = re.findall(r"(?im)^(?:file\d+=)?\s*(https?://\S+)", body)
        r.add("Request", "fail", "this is a playlist file, not the stream itself"
              + (f"; it points to {', '.join(redact_url(x) for x in links[:3])}" if links else ""),
              "Use the stream address inside the playlist as the URL." if links else None)
        return
    r.add("Request", "ok", f"{status} · {desc or 'no Icecast headers'}")
    if not ctype.startswith(("audio/", "application/ogg", "application/octet-stream")):
        r.add("Request", "warn", f"the content type is {ctype or 'missing'}, not audio",
              "If the next steps show no audio, this isn't the stream URL.")

    # 7. Audio ----------------------------------------------------------------
    try:
        metaint = int(headers.get("icy-metaint", "0") or 0)
    except ValueError:
        metaint = 0
    audio = bytearray()
    titles: list[str] = []
    since, end = 0, time.monotonic() + listen_s
    try:
        while time.monotonic() < end and len(audio) < 4_000_000:
            if metaint:
                need = metaint - since
                chunk = f.read1(min(need, 16384))
                if not chunk:
                    break
                audio += chunk
                since += len(chunk)
                if since == metaint:
                    lb = f.read(1)
                    if not lb:
                        break
                    if lb[0]:
                        blk = f.read(lb[0] * 16)
                        t = parse_icy_metadata(blk).get("StreamTitle") or decode_icy(blk)
                        if t and (not titles or titles[-1] != t):
                            titles.append(t)
                    since = 0
            else:
                chunk = f.read1(16384)
                if not chunk:
                    break
                audio += chunk
    except (TimeoutError, socket.timeout):
        pass
    finally:
        sock.close()
    secs = listen_s - max(0.0, end - time.monotonic())
    if not audio:
        r.add("Audio", "fail", "connected and accepted, but no audio arrived",
              "The mount may have no source connected right now (the encoder upstream is off).")
        return
    kbps = len(audio) * 8 / 1000 / max(secs, 0.1)
    try:
        br = int(headers.get("icy-br", "0").split(",")[0] or 0)
    except ValueError:
        br = 0
    rate = f"{len(audio) / 1024:.0f} KB in {secs:.1f}s (~{kbps:.0f} kbps" + (f"; it says {br} kbps)" if br else ")")
    meta = (f"; metadata every {metaint} bytes" + (f", title: {titles[-1]!r}" if titles else ", no title yet")) \
        if metaint else "; no metadata (metadata cues can't work on this stream)"
    slow = br and kbps < br * 0.6 and secs >= 2
    r.add("Audio", "warn" if slow or not metaint else "ok", rate + meta,
          ("Audio is arriving slower than its bitrate: the link is too slow or congested, and the feed "
           "will keep running dry." if slow else None)
          or (None if metaint else "Use relays (GPIO), UDP messages or the cue API for cues on this stream."))

    # 8. Decode ---------------------------------------------------------------
    fmt = _FMT.get(ctype)
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-v", "info"] + (["-f", fmt] if fmt else []) + \
        ["-i", "pipe:0", "-t", "2", "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, input=bytes(audio[:2_000_000]), capture_output=True, timeout=20)
    except FileNotFoundError:
        r.add("Decode", "warn", "ffmpeg isn't available here, so decoding wasn't checked")
        return
    except subprocess.TimeoutExpired:
        r.add("Decode", "warn", "ffmpeg took too long to decode a few seconds")
        return
    err = p.stderr.decode("utf-8", "replace")
    m = re.search(r"Audio: ([^\n]+)", err)
    if m and p.returncode == 0:
        r.add("Decode", "ok", f"decodes as {m.group(1).strip()}")
    else:
        tail = [ln for ln in err.strip().splitlines() if ln.strip()][-2:]
        r.add("Decode", "fail", "the data that arrived isn't audio ffmpeg can decode"
              + (f" ({' / '.join(tail)[:200]})" if tail else ""),
              "The URL may point at something other than the stream, or the format is unusual.")


def diagnose_many(targets: list[dict], **kw) -> list[dict]:
    """Diagnose several URLs at once: [{"url", "username", "password"}] -> reports, same order."""
    with cf.ThreadPoolExecutor(max(1, min(4, len(targets)))) as ex:
        futs = [ex.submit(diagnose_stream, t["url"], t.get("username"), t.get("password"), **kw) for t in targets]
        return [fu.result() for fu in futs]


if __name__ == "__main__":  # python -m marketcast.diagnose URL [user password]
    import json
    import sys
    a = sys.argv[1:]
    if not a:
        print("usage: python -m marketcast.diagnose URL [username password]")
        sys.exit(2)
    rep = diagnose_stream(a[0], a[1] if len(a) > 1 else None, a[2] if len(a) > 2 else None)
    for s in rep["steps"]:
        mark = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL", "info": "info"}[s["status"]]
        print(f"[{mark}] {s['step']}: {s['detail']}")
        if s.get("hint"):
            print(f"       -> {s['hint']}")
    print("\n" + rep["summary"])
    if os.environ.get("JSON"):
        print(json.dumps(rep, indent=2))
    sys.exit(0 if rep["result"] != "fail" else 1)
