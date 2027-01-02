# AMBER voice server

Voice and chat server used by AMBERV2RAY and AMBERMANAGER. It runs LiveKit (voice) and a small token server (group voice, group chat, support chat, customer call, notifications).

## Install (Debian 12 VPS)

Put `token_server.py` and `install.sh` in the GitHub repo root (branch `main`), then on the VPS:

    curl -fsSL https://raw.githubusercontent.com/noelrubio143/amber-voice/main/install.sh | sudo bash

The installer prints the voice server URL and the admin key when it finishes. Keep the admin key private.

To remove: `sudo bash install.sh --uninstall`

## Health check

    curl https://<domain>:8443/api/health

## Endpoints used by the apps

- Group voice: `/api/gccall/join`, `/api/gccall/who`
- Group chat: `/api/gc/msgs`, `/api/gc/send`, `/api/gc/ban`, `/api/gc/delete`, `/api/gc/clear`
- Support chat: `/api/support/send`, `/msgs`, `/threads`, `/thread`, `/reply`, `/delete`, `/clear`
- Customer call: `/api/call/start`, `/answer`, `/end`, `/status`, `/ringing`
- Notifications: `/api/notify/user`, `/api/notify/admin`
- Owner check: `/api/admin/check`
