#!/usr/bin/env bash
# AMBER voice room installer  -  LiveKit + token/seat server + Caddy (HTTPS)  -  Debian 12
#
#   curl -fsSL https://raw.githubusercontent.com/noelrubio143/amber-voice/main/install.sh | sudo bash
#   (optional)  DOMAIN=voice.example.com  - otherwise <ip>.sslip.io is used
#   sudo bash install.sh --uninstall
set -euo pipefail

REPO_RAW="${REPO_RAW:-https://raw.githubusercontent.com/noelrubio143/amber-voice/main}"
CONF_DIR=/etc/amber-voice
APP_DIR=/opt/amber-voice
LIVEKIT_IMAGE="${LIVEKIT_IMAGE:-livekit/livekit-server:latest}"

red()  { printf '\033[31m%s\033[0m\n' "$*"; }
info() { printf '\033[36m==> %s\033[0m\n' "$*"; }

[ "$(id -u)" -eq 0 ] || { red "Run as root (use sudo)."; exit 1; }

if [ "${1:-}" = "--uninstall" ]; then
  info "Removing AMBER voice"
  systemctl disable --now amber-voice 2>/dev/null || true
  rm -f /etc/systemd/system/amber-voice.service
  docker rm -f amber-livekit 2>/dev/null || true
  rm -rf "$APP_DIR"
  echo "Kept $CONF_DIR (keys) and Caddy. Delete them manually if you want."
  exit 0
fi

if [ -r /etc/os-release ]; then . /etc/os-release; fi
[ "${ID:-}" = "debian" ] && [ "${VERSION_ID:-}" = "12" ] || red "Warning: made for Debian 12, you have ${PRETTY_NAME:-unknown}. Continuing anyway."

for p in 80 443; do
  if ss -ltn "( sport = :$p )" | grep -q LISTEN && ! systemctl is-active --quiet caddy; then
    red "Port $p is already in use by another program. Stop it first."; exit 1
  fi
done

info "Installing packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y curl ca-certificates openssl python3 docker.io caddy
systemctl enable --now docker

PUBLIC_IP="$(curl -4fsS https://api.ipify.org || true)"
[ -n "$PUBLIC_IP" ] || { red "Could not detect public IPv4."; exit 1; }
DOMAIN="${DOMAIN:-$(echo "$PUBLIC_IP" | tr . -).sslip.io}"

mkdir -p "$CONF_DIR" "$APP_DIR"
chmod 700 "$CONF_DIR"

# keep the same keys when re-running, so the app keeps working
if [ -f "$CONF_DIR/env" ]; then
  info "Existing config found, reusing keys"
  set -a; . "$CONF_DIR/env"; set +a
else
  LIVEKIT_API_KEY="API$(openssl rand -hex 6)"
  LIVEKIT_API_SECRET="$(openssl rand -hex 24)"
  ADMIN_KEY="$(openssl rand -hex 16)"
fi

cat > "$CONF_DIR/env" <<ENV
LIVEKIT_API_KEY=$LIVEKIT_API_KEY
LIVEKIT_API_SECRET=$LIVEKIT_API_SECRET
LIVEKIT_URL_INTERNAL=http://127.0.0.1:7880
PUBLIC_WS_URL=wss://$DOMAIN
ADMIN_KEY=$ADMIN_KEY
SEATS=20
MAX_LISTENERS=200
BIND=127.0.0.1:8787
ENV
chmod 600 "$CONF_DIR/env"

cat > "$CONF_DIR/livekit.yaml" <<YAML
port: 7880
rtc:
  tcp_port: 7881
  udp_port: 7882
  use_external_ip: true
room:
  auto_create: true
  empty_timeout: 60
keys:
  $LIVEKIT_API_KEY: $LIVEKIT_API_SECRET
logging:
  level: info
YAML
chmod 600 "$CONF_DIR/livekit.yaml"

info "Token / seat server"
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
if [ -n "$SELF_DIR" ] && [ -f "$SELF_DIR/token_server.py" ]; then
  install -m 755 "$SELF_DIR/token_server.py" "$APP_DIR/token_server.py"
else
  curl -fsSL "$REPO_RAW/token_server.py" -o "$APP_DIR/token_server.py"
  chmod 755 "$APP_DIR/token_server.py"
fi

cat > /etc/systemd/system/amber-voice.service <<UNIT
[Unit]
Description=AMBER voice token/seat server
After=network.target

[Service]
EnvironmentFile=$CONF_DIR/env
ExecStart=/usr/bin/python3 $APP_DIR/token_server.py
Restart=always
User=nobody
Group=nogroup
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
# nobody must be able to read the env through systemd only (root reads it), so nothing else to do

info "LiveKit server (Docker)"
docker rm -f amber-livekit >/dev/null 2>&1 || true
docker pull "$LIVEKIT_IMAGE"
docker run -d --name amber-livekit --restart unless-stopped --network host \
  -v "$CONF_DIR/livekit.yaml:/livekit.yaml:ro" \
  "$LIVEKIT_IMAGE" --config /livekit.yaml >/dev/null

info "Caddy (HTTPS for $DOMAIN)"
cat > /etc/caddy/Caddyfile <<CADDY
$DOMAIN {
    handle /api/* {
        reverse_proxy 127.0.0.1:8787
    }
    handle {
        reverse_proxy 127.0.0.1:7880
    }
}
CADDY

systemctl daemon-reload
systemctl enable --now amber-voice
systemctl restart amber-voice
systemctl enable caddy
systemctl restart caddy

if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  info "Opening firewall (ufw)"
  ufw allow 80/tcp; ufw allow 443/tcp; ufw allow 7881/tcp; ufw allow 7882/udp
fi

sleep 3
if curl -fsS "http://127.0.0.1:8787/api/health" >/dev/null; then
  echo; info "DONE"
else
  red "Token server did not answer. Check: journalctl -u amber-voice -n 50"
fi

cat <<OUT

  Voice server URL (put this in the app, VoiceConfig.kt):

      https://$DOMAIN

  Admin key (keep secret):  $ADMIN_KEY

  If you use a cloud firewall / security group, open:
      80/tcp  443/tcp  7881/tcp  7882/udp

  Check it:   curl https://$DOMAIN/api/health
  Logs:       journalctl -u amber-voice -f      |   docker logs -f amber-livekit
  Moderation: see README.md  (kick / take a user off a seat)
  Remove:     sudo bash install.sh --uninstall

OUT
