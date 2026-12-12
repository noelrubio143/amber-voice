# amber-voice

Voice room server for the AMBERYOUTUBE app: **LiveKit** + a small token/seat server + Caddy (HTTPS).
One room per video, 20 seats, open mic for whoever sits on a seat.

## Install (Debian 12 VPS)

```bash
curl -fsSL https://raw.githubusercontent.com/noelrubio143/amber-voice/main/install.sh | sudo bash
```

- Uses `<your-ip>.sslip.io` for HTTPS automatically. To use your own domain (A record -> VPS IP):
  `curl -fsSL .../install.sh | sudo DOMAIN=voice.example.com bash`
- At the end it prints the **Voice server URL** (put it in `VoiceConfig.kt` in the app) and the **Admin key**.
- Open in your provider firewall: `80/tcp 443/tcp 7881/tcp 7882/udp`.
- Re-running the script keeps the same keys.

Check: `curl https://<domain>/api/health`

## How it works

| Piece | Job |
|---|---|
| LiveKit (Docker) | carries the voice (WebRTC) |
| `token_server.py` | gives each viewer a listen-only token, and moves them to a seat (1-20) when they tap one |
| Caddy | HTTPS; `/api/*` -> token server, everything else -> LiveKit |

Room name = video id, so everybody watching the same video is in the same room.

## Moderation

```bash
KEY=<admin key>; URL=https://<domain>
# who is in the room?
curl -H "X-Admin-Key: $KEY" "$URL/api/admin/list?room=<room>"
# take someone off their seat (they stay as listener)
curl -X POST -H "X-Admin-Key: $KEY" -d '{"room":"<room>","identity":"<id>"}' $URL/api/admin/unseat
# kick someone out
curl -X POST -H "X-Admin-Key: $KEY" -d '{"room":"<room>","identity":"<id>"}' $URL/api/admin/kick
```

## Settings

`/etc/amber-voice/env`: `SEATS` (default 20), `MAX_LISTENERS` per room (default 200).
After editing: `sudo systemctl restart amber-voice`.

## Remove

`sudo bash install.sh --uninstall`

License: the LiveKit server is Apache-2.0.
