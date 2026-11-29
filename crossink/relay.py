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
  READER_IP    reader's address on the local network (default 192.168.29.54)
  READER_PORT  reader's port (default 80)
  RELAY_PORT   port this relay listens on (default 8765)
  RELAY_TOKEN  shared token; if unset, one is generated on first run and
               stored in token.txt next to this script (and printed at start)

Run:  python relay.py        (Ctrl+C stops it)
"""

import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
READER_IP = os.environ.get("READER_IP", "192.168.29.54")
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


def reader_base():
    if READER_PORT == "80":
        return "http://" + READER_IP
    return "http://" + READER_IP + ":" + READER_PORT


def stamp():
    return time.strftime("%H:%M:%S")


def call_reader_status():
    req = urllib.request.Request(reader_base() + "/api/status", method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status, resp.read()


def call_reader_upload(filename, data):
    boundary = "----crossink-relay-" + secrets.token_hex(8)
    head = (
        "--" + boundary + "\r\n"
        'Content-Disposition: form-data; name="file"; filename="' + filename + '"\r\n'
        "Content-Type: application/epub+zip\r\n\r\n"
    ).encode()
    tail = ("\r\n--" + boundary + "--\r\n").encode()
    body = head + data + tail
    req = urllib.request.Request(
        reader_base() + "/upload?path=/web",
        data=body,
        method="POST",
        headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.status, resp.read()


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
    print("Forwarding to reader at", reader_base())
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
