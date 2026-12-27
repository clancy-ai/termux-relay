#!/usr/bin/env python3
"""
CrossInk Relay — a tiny, single-purpose bridge.

It listens on this phone for exactly three requests from Muse (arriving over
the Tailscale network) and forwards them to a CrossInk e-reader on the local
Wi-Fi. Nothing else is implemented, on purpose:

  GET  /ping          -> {"ok": true}                       (bridge liveness)
  GET  /reader-status -> proxies GET  http://<reader>/api/status
  POST /upload-epub   -> proxies POST http://<reader>/upload?path=/web
                         (header X-Filename: <name>.epub, body: the EPUB file)

Every request must carry the shared token in the X-Relay-Token header.
The relay can only ever talk to the one reader address configured below.
It reads nothing from the phone and serves no files.

Config (environment variables, all optional):
  READER_IP    reader's address on the local network. If unset, the relay
               finds the reader automatically: it scans the phone's current
               Wi-Fi subnet for a device answering GET /api/status, so it
               works on any network without reconfiguring. Set READER_IP
               only to override discovery.
  READER_PORT  reader's port (default 80)
  RELAY_PORT   port this relay listens on (default 8765)
  RELAY_TOKEN  shared token; if unset, one is generated on first run and
               stored in token.txt next to this script (and printed at start)

Run:  python relay.py        (Ctrl+C stops it)
"""

import ipaddress
import json
import os
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
READER_IP = os.environ.get("READER_IP", "").strip()  # empty = auto-discover
READER_PORT = os.environ.get("READER_PORT", "80")
RELAY_PORT = int(os.environ.get("RELAY_PORT", "8765"))
TOKEN_FILE = os.path.join(BASE, "token.txt")
MAX_UPLOAD = 64 * 1024 * 1024  # 64 MB


def load_token():
    env = os.environ.get("RELAY_TOKEN", "").strip()
    if env:
        return env
    if os.path.exists(TOKEN_FILE):
        saved = open(TOKEN_FILE).read().strip()
        if saved:
            return saved
    token = secrets.token_urlsafe(24)
    with open(TOKEN_FILE, "w") as f:
        f.write(token + "\n")
    return token


TOKEN = load_token()


def stamp():
    return time.strftime("%H:%M:%S")


# --- Reader auto-discovery -------------------------------------------------
# The reader's IP changes with the Wi-Fi network, so instead of hardcoding
# it, scan the phone's current local subnet(s) for the one device that
# answers GET /api/status like a CrossInk reader. Result is cached and
# re-discovered automatically if a request to it fails.

_discovered_ip = None
_discovery_lock = threading.Lock()


def _interface_ipv4s():
    """IPv4 address of every network interface, via SIOCGIFADDR ioctls.

    This is what finds the hotspot subnet: when the phone is the access
    point, that interface is not the default route, so route-based tricks
    never see it.
    """
    addrs = set()
    try:
        import fcntl
        import struct
    except ImportError:
        return addrs
    try:
        names = [name for _idx, name in socket.if_nameindex()]
    except OSError:
        return addrs
    for name in names:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                packed = fcntl.ioctl(
                    s.fileno(), 0x8915,  # SIOCGIFADDR
                    struct.pack("256s", name[:15].encode()))
                addrs.add(socket.inet_ntoa(packed[20:24]))
            finally:
                s.close()
        except OSError:
            continue
    return addrs


def _local_ipv4s():
    """This phone's own IPv4 addresses on local networks (no Tailscale)."""
    found = set(_interface_ipv4s())
    # UDP "connect" trick: reveals the source address for the default route
    # without sending anything.
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        found.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(info[4][0])
    except OSError:
        pass
    keep = []
    for ip in found:
        addr = ipaddress.ip_address(ip)
        # Private LAN ranges only; this excludes loopback and the
        # 100.64.0.0/10 Tailscale range.
        if addr.is_private and not addr.is_loopback and not addr.is_link_local:
            keep.append(ip)
    return keep


def _probe(ip):
    """Return ip if it answers /api/status like a CrossInk reader."""
    url = "http://" + ip + ("" if READER_PORT == "80" else ":" + READER_PORT)
    try:
        req = urllib.request.Request(url + "/api/status", method="GET")
        with urllib.request.urlopen(req, timeout=0.8) as resp:
            if resp.status != 200:
                return None
            body = resp.read(65536)
        data = json.loads(body.decode("utf-8", "replace"))
        if isinstance(data, dict) and data:
            return ip
    except Exception:
        return None
    return None


def _arp_ips():
    """IPs in the kernel ARP table — hotspot clients show up here even
    though Android hides the hotspot interface from apps."""
    ips = []
    try:
        with open("/proc/net/arp") as fh:
            lines = fh.read().splitlines()[1:]
        for line in lines:
            parts = line.split()
            if len(parts) >= 4 and parts[3] != "00:00:00:00:00:00":
                ips.append(parts[0])
    except OSError:
        pass
    return ips


def _mdns_ip():
    """Resolve the reader's mDNS name, if the resolver supports it."""
    try:
        return socket.gethostbyname("crosspoint.local")
    except OSError:
        return None


# Reader IP on the user's phone hotspot, provided by him 2026-12-27.
# Android hides the hotspot subnet from discovery, so when nothing else
# finds the reader, default to this address.
_PROVIDED_HOTSPOT_IP = "10.145.17.248"

# Standard hotspot/tethering subnets, scanned only if nothing else works.
_FALLBACK_SUBNETS = [
    "192.168.43.0/24",   # Android hotspot (classic)
    "192.168.137.0/24",  # Windows / some Android
    "172.20.10.0/24",    # iPhone hotspot
    "192.168.49.0/24",   # Wi-Fi Direct
]


def discover_reader():
    """Find the reader: mDNS name, ARP table, own subnets, hotspot ranges."""
    mdns = _mdns_ip()
    print(f"[{stamp()}] discovery: crosspoint.local -> {mdns or 'unresolved'}")
    if mdns and _probe(mdns):
        print(f"[{stamp()}] discovery: reader found at {mdns} (mDNS)")
        return mdns
    arp = _arp_ips()
    print(f"[{stamp()}] discovery: ARP table {arp or 'empty'}")
    for ip in arp:
        if _probe(ip):
            print(f"[{stamp()}] discovery: reader found at {ip} (ARP)")
            return ip
    candidates = []
    own_ips = _local_ipv4s()
    subnets = []
    for own in own_ips:
        net = ipaddress.ip_network(own + "/24", strict=False)
        subnets.append(str(net))
        for host in net.hosts():
            ip = str(host)
            if ip != own:
                candidates.append(ip)
    print(f"[{stamp()}] discovery: phone IPs {own_ips or 'none'}, "
          f"scanning subnets {subnets or 'none'}")
    print(f"[{stamp()}] discovery: scanning {len(candidates)} addresses "
          f"for the reader...")
    with ThreadPoolExecutor(max_workers=64) as pool:
        for ip in pool.map(_probe, candidates):
            if ip:
                print(f"[{stamp()}] discovery: reader found at {ip}")
                return ip
    print(f"[{stamp()}] discovery: own subnets empty; "
          f"defaulting to provided hotspot IP {_PROVIDED_HOTSPOT_IP}")
    if _probe(_PROVIDED_HOTSPOT_IP):
        print(f"[{stamp()}] discovery: reader found at "
              f"{_PROVIDED_HOTSPOT_IP} (provided hotspot default)")
        return _PROVIDED_HOTSPOT_IP
    print(f"[{stamp()}] discovery: provided IP did not answer; "
          f"trying hotspot ranges {_FALLBACK_SUBNETS}")
    fallback = []
    for cidr in _FALLBACK_SUBNETS:
        fallback.extend(str(h) for h in ipaddress.ip_network(cidr).hosts())
    with ThreadPoolExecutor(max_workers=64) as pool:
        for ip in pool.map(_probe, fallback):
            if ip:
                print(f"[{stamp()}] discovery: reader found at {ip} "
                      f"(hotspot range)")
                return ip
    print(f"[{stamp()}] discovery: no reader answered "
          f"(is it in File Transfer mode on this Wi-Fi?)")
    return None


_manual_ip = None
_LAST_IP_FILE = os.path.join(BASE, "last_reader_ip.txt")


def set_manual_ip(ip):
    """Accept a reader IP told to Muse by the user (hotspot case, where
    Android hides the subnet from discovery). Private IPv4 only."""
    global _manual_ip, _discovered_ip
    addr = ipaddress.ip_address(ip)
    if addr.version != 4 or not addr.is_private:
        raise ValueError("reader IP must be a private IPv4 address")
    _manual_ip = ip
    _discovered_ip = ip
    try:
        with open(_LAST_IP_FILE, "w") as fh:
            fh.write(ip + "\n")
    except OSError:
        pass
    print(f"[{stamp()}] reader IP set manually: {ip}")
    return ip


def _last_known_ip():
    try:
        with open(_LAST_IP_FILE) as fh:
            ip = fh.read().strip()
        ipaddress.ip_address(ip)
        return ip
    except (OSError, ValueError):
        return None


def reader_ip(force_rediscover=False):
    global _discovered_ip
    if READER_IP:
        print(f"[{stamp()}] reader IP finalised: {READER_IP} (from READER_IP)")
        return READER_IP
    if _manual_ip and not force_rediscover:
        print(f"[{stamp()}] reader IP finalised: {_manual_ip} (manual)")
        return _manual_ip
    with _discovery_lock:
        if force_rediscover:
            _discovered_ip = None
        if _discovered_ip is None:
            last = _last_known_ip()
            if last and _probe(last):
                print(f"[{stamp()}] discovery: reader found at {last} "
                      f"(last known)")
                _discovered_ip = last
            else:
                _discovered_ip = discover_reader()
        print(f"[{stamp()}] reader IP finalised: "
              f"{_discovered_ip or 'NOT FOUND'}")
        return _discovered_ip


def reader_base(ip):
    if READER_PORT == "80":
        return "http://" + ip
    return "http://" + ip + ":" + READER_PORT


def _with_reader(call):
    """Run call(ip); on failure, re-discover once and retry."""
    ip = reader_ip()
    if ip is None:
        raise RuntimeError("reader not found on this Wi-Fi network")
    print(f"[{stamp()}] hitting reader at {reader_base(ip)}")
    try:
        return call(ip)
    except Exception:
        if READER_IP:
            raise
        print(f"[{stamp()}] reader at {ip} failed; re-discovering...")
        ip = reader_ip(force_rediscover=True)
        if ip is None:
            raise RuntimeError("reader not found on this Wi-Fi network")
        print(f"[{stamp()}] hitting reader at {reader_base(ip)} (retry)")
        return call(ip)


def call_reader_status():
    def call(ip):
        req = urllib.request.Request(reader_base(ip) + "/api/status", method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.read()
    return _with_reader(call)


def call_reader_upload(filename, data):
    boundary = "----crossink-relay-" + secrets.token_hex(8)
    head = (
        "--" + boundary + "\r\n"
        'Content-Disposition: form-data; name="file"; filename="' + filename + '"\r\n'
        "Content-Type: application/epub+zip\r\n\r\n"
    ).encode()
    tail = ("\r\n--" + boundary + "--\r\n").encode()
    body = head + data + tail

    def call(ip):
        req = urllib.request.Request(
            reader_base(ip) + "/upload?path=/web",
            data=body,
            method="POST",
            headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, resp.read()
    return _with_reader(call)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # silence the default logger
        pass

    def _reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        return self.headers.get("X-Relay-Token", "") == TOKEN

    def do_GET(self):
        if not self._authorized():
            print(f"[{stamp()}] rejected request without valid token: GET {self.path}")
            return self._reply(401, {"error": "unauthorized"})
        if self.path == "/ping":
            print(f"[{stamp()}] ping -> ok")
            return self._reply(200, {"ok": True, "relay": "crossink-relay"})
        if self.path == "/reader-status":
            try:
                status, body = call_reader_status()
                print(f"[{stamp()}] reader-status -> reader answered {status}")
                return self._reply(200, {"reader_status": status,
                                         "reader_body": body.decode("utf-8", "replace")})
            except Exception as e:
                print(f"[{stamp()}] reader-status -> reader unreachable: {e}")
                return self._reply(502, {"error": "reader unreachable: " + str(e)})
        print(f"[{stamp()}] unknown route: GET {self.path}")
        return self._reply(404, {"error": "no such route"})

    def do_POST(self):
        if not self._authorized():
            print(f"[{stamp()}] rejected request without valid token: POST {self.path}")
            return self._reply(401, {"error": "unauthorized"})
        if self.path == "/set-reader-ip":
            length = int(self.headers.get("Content-Length", "0"))
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
                ip = set_manual_ip(str(payload.get("ip", "")).strip())
            except Exception as e:
                return self._reply(400, {"error": str(e)})
            return self._reply(200, {"ok": True, "reader_ip": ip})
        if self.path != "/upload-epub":
            print(f"[{stamp()}] unknown route: POST {self.path}")
            return self._reply(404, {"error": "no such route"})
        filename = os.path.basename(self.headers.get("X-Filename", "").strip())
        if not filename.endswith(".epub") or filename in ("", ".epub"):
            return self._reply(400, {"error": "X-Filename must be a plain .epub filename"})
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_UPLOAD:
            return self._reply(400, {"error": "missing or oversized body"})
        data = self.rfile.read(length)
        try:
            status, body = call_reader_upload(filename, data)
            print(f"[{stamp()}] upload-epub {filename} ({length} bytes) -> reader answered {status}")
            return self._reply(200, {"reader_status": status,
                                     "reader_body": body.decode("utf-8", "replace")})
        except Exception as e:
            print(f"[{stamp()}] upload-epub {filename} -> reader unreachable: {e}")
            return self._reply(502, {"error": "reader unreachable: " + str(e)})


def main():
    server = ThreadingHTTPServer(("0.0.0.0", RELAY_PORT), Handler)
    print("=" * 56)
    print("CrossInk Relay is listening on port", RELAY_PORT)
    if READER_IP:
        print("Forwarding to reader at", reader_base(READER_IP), "(fixed)")
    else:
        print("Reader will be auto-discovered on the current Wi-Fi network")
    print()
    print("Your token (tell it to Muse once):")
    print("   ", TOKEN)
    print()
    print("Leave this running while transferring. Ctrl+C stops it.")
    print("=" * 56)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nRelay stopped.")
        sys.exit(0)


if __name__ == "__main__":
    main()
