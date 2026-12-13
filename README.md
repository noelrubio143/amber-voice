# amber-voice

Voice room server for the AMBERYOUTUBE app: **LiveKit** + a small token/seat server + Caddy (HTTPS).
One room per video, 10 seats, open mic for whoever sits on a seat, chat for everybody.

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
| `token_server.py` | gives each viewer a listen-only token, and moves them to a seat (1-10) when they tap one; also the chat, rooms, locks and bans |
| Caddy | HTTPS; `/api/*` -> token server, everything else -> LiveKit |

Room name = video id, so everybody watching the same video is in the same room.

## Admin (in the app)

1. In the app open **Rooms**, **long-press the title** and type the Admin key
   (`sudo grep ADMIN_KEY /etc/amber-voice/env`). It stays on that phone only, never in the APK or GitHub.
   Wrong key = "Wrong admin key". Type `x` to turn admin off.
2. From then on every room you enter has you as **admin**: you join with a 👑 avatar, you can enter
   **every room** (locked, full) without a passcode, and nobody can ban you.
3. **Long-press an avatar** (a seat) → *Take off seat / Kick / Ban*. This also works on the person who made the room.
4. In the **Rooms list, long-press a room name** → *Ban owner & delete room* or *Delete room*.
   You can delete every room. (Ban = that phone can never join, chat or create rooms again.)
5. There is always a permanent **Admin Room 👑** at the top of the list. Anybody can enter it. It cannot be
   deleted or locked.

Bans are per phone (device id). List them / undo one:

```bash
KEY=<admin key>; URL=https://<domain>
curl -H "X-Admin-Key: $KEY" $URL/api/admin/bans
curl -X POST -H "X-Admin-Key: $KEY" -d '{"device":"<device id>"}' $URL/api/admin/unban
```

Rooms and bans are saved in `/var/lib/amber-voice/state.json`, so a restart does not forget them.

## Locked rooms

The person who made a room can **lock** it (chip "🔒 Lock" inside the room) with a **4-digit passcode**.
A locked room always has a passcode. Only the creator and the admin walk in without it; everybody else has to type it.
After 30 wrong passcodes in 10 minutes a room refuses all guesses for a while (the creator and admin still enter).

## Chat

Every video room has a chat that works **without joining the voice room**. "X joined" / "X left" lines show who came in.
The chat only lives in the server's memory (last 100 messages, dropped after an idle hour).

## Admin key

- The installer prints it at the end and saves it in `/etc/amber-voice/env` (`ADMIN_KEY=`).
- See it again: `sudo grep ADMIN_KEY /etc/amber-voice/env`
- Treat it like a password: whoever has it is admin. Do not commit it or share it.
- Change it: edit `ADMIN_KEY` in `/etc/amber-voice/env`, then `sudo systemctl restart amber-voice`.
- `LIVEKIT_API_SECRET` in the same file is secret too. Do not put it in the app.

## Room names

Room = `s<service>_<video id>`. For a normal YouTube video the service is `0`,
so `https://www.youtube.com/watch?v=dQw4w9WgXcQ` is the room `s0_dQw4w9WgXcQ`.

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

## Rate limit (VPN friendly)

Requests are counted **per phone** (its device id), not per IP, so many people on one VPN
address never block each other. Each IP only has a high ceiling against floods.
`/etc/amber-voice/env` (all optional): `RATE_PER_MIN` (per phone, default 40),
`RATE_IP_PER_MIN` (per IP, default 1000), `RATE_NOID_PER_MIN` (old apps without a device id, default 200).
Bans are per phone too, never per IP.

## Settings

`/etc/amber-voice/env`: `SEATS` (default 10), `MAX_LISTENERS` per room (default 200).
After editing: `sudo systemctl restart amber-voice`.

## Remove

`sudo bash install.sh --uninstall`

License: the LiveKit server is Apache-2.0.
