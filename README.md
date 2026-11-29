# termux-relay

Small relays that run in Termux on a phone and let Muse reach devices on
the home network, over Tailscale. Each relay is single-purpose and
token-gated.

## crossink/ — CrossInk e-reader relay

Lets Muse put EPUBs on a CrossInk e-reader (Xteink X4) with no laptop
involved:

```
Muse ──(Tailscale, encrypted)──> crossink/relay.py on the phone
                                     │  (home Wi-Fi)
                                     └──> reader's API ──> /web/<domain>.epub
```

The script listens on port **8765** for exactly three requests, each of
which must carry a shared token in the `X-Relay-Token` header:

| Request | What it does |
|---|---|
| `GET /ping` | Answers `{"ok": true}` — bridge liveness check |
| `GET /reader-status` | Forwards to the reader's `GET /api/status` |
| `POST /upload-epub` | Takes an EPUB body + `X-Filename` header and forwards it to the reader's `POST /upload?path=/web` |

That is the complete list. The script can only ever talk to the one reader
address it is configured with. It reads nothing from the phone, serves no
files, and has no other routes. Every request it receives is printed on
screen, so the Termux window is the audit log.

### Setup (Termux, one time)

```sh
pkg install -y python git
git clone https://github.com/clancy-ai/termux-relay.git
```

### Run it (only when transferring)

1. Reader: open **File Transfer → Join a Network** and leave it there.
2. Phone: Tailscale connected, on the same Wi-Fi as the reader.
3. Termux:

```sh
cd ~/termux-relay/crossink
python relay.py
```

On first run it generates a token, saves it to `token.txt` (gitignored),
and prints it — tell the token to Muse once. Stop the relay any time
with **Ctrl+C**.

### Configuration (optional, environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `READER_IP` | `192.168.29.54` | Reader's address on the local network |
| `READER_PORT` | `80` | Reader's port |
| `RELAY_PORT` | `8765` | Port the relay listens on |
| `RELAY_TOKEN` | *(from token.txt)* | Shared token override |

Example: `READER_IP=192.168.29.60 python relay.py`

Python 3 standard library only — no pip installs needed.
