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
  echo "Kept $CONF_DIR (keys), Caddy, swap and zram. Delete them manually if you want."
  exit 0
fi

if [ -r /etc/os-release ]; then . /etc/os-release; fi
[ "${ID:-}" = "debian" ] && [ "${VERSION_ID:-}" = "12" ] || red "Warning: made for Debian 12, you have ${PRETTY_NAME:-unknown}. Continuing anyway."

# 80/443 stay with gomux. App = 8443/tcp, voice = 8880 tcp+udp.
if ss -ltn "( sport = :8443 )" | grep -q LISTEN && ! systemctl is-active --quiet caddy; then
  red "Port 8443 is already in use by another program. Stop it first."; exit 1
fi

export DEBIAN_FRONTEND=noninteractive

# ---------- memory: 4 GB swap file + zram (50% of RAM) for small VPS ----------
setup_swap() {
  if swapon --show=NAME --noheadings | grep -q '^/swapfile'; then
    info "Swap file already active"; return
  fi
  local avail_kb
  avail_kb="$(df --output=avail -k / | tail -1 | tr -d ' ')"
  if [ "$avail_kb" -lt 5242880 ]; then
    red "Less than 5 GB free on / - skipping the 4 GB swap file."; return
  fi
  info "Creating 4 GB swap file"
  swapoff /swapfile 2>/dev/null || true
  rm -f /swapfile
  fallocate -l 4G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=4096 status=none
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  if ! swapon --priority 10 /swapfile 2>/dev/null; then
    # some filesystems do not like fallocate files: write real zeros instead
    dd if=/dev/zero of=/swapfile bs=1M count=4096 status=none
    chmod 600 /swapfile; mkswap /swapfile >/dev/null
    swapon --priority 10 /swapfile || { red "swapon failed (this VPS may not allow swap)."; rm -f /swapfile; return; }
  fi
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw,pri=10 0 0' >> /etc/fstab
}

setup_zram() {
  info "Setting up zram (50% of RAM)"
  if ! apt-get install -y zram-tools; then
    red "Could not install zram-tools - continuing with the swap file only."; return
  fi
  cat > /etc/default/zramswap <<ZRAM
ALGO=zstd
PERCENT=50
PRIORITY=100
ZRAM
  systemctl enable zramswap >/dev/null 2>&1 || true
  systemctl restart zramswap || red "zram is not available on this VPS - continuing with the swap file only."
  echo 'vm.swappiness=100' > /etc/sysctl.d/99-amber-swap.conf
  sysctl -p /etc/sysctl.d/99-amber-swap.conf >/dev/null 2>&1 || true
}

# repair an interrupted earlier install (e.g. it ran out of memory)
dpkg --configure -a || true
apt-get -f install -y || true

setup_swap

info "Installing packages"
apt-get update -y
if ! command -v docker >/dev/null && [ ! -f /etc/docker/daemon.json ]; then
  mkdir -p /etc/docker
  echo '{ "iptables": false, "ip6tables": false, "bridge": "none" }' > /etc/docker/daemon.json
fi
apt-get install -y curl ca-certificates openssl python3 docker.io caddy certbot
setup_zram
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
PUBLIC_WS_URL=wss://$DOMAIN:8443
ADMIN_KEY=$ADMIN_KEY
STAFF_KEYS=${STAFF_KEYS:-}
SEATS=10
MAX_LISTENERS=200
BIND=127.0.0.1:8787
ENV
chmod 600 "$CONF_DIR/env"

cat > "$CONF_DIR/livekit.yaml" <<YAML
port: 7880
rtc:
  tcp_port: 8880
  udp_port: 8880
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

for f in messenger.py chat.html; do
  if [ -n "$SELF_DIR" ] && [ -f "$SELF_DIR/$f" ]; then install -m 644 "$SELF_DIR/$f" "$APP_DIR/$f"
  else curl -fsSL "$REPO_RAW/$f" -o "$APP_DIR/$f"; chmod 644 "$APP_DIR/$f"; fi
done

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
# keeps rooms and bans over a restart: /var/lib/amber-voice
StateDirectory=amber-voice

[Install]
WantedBy=multi-user.target
UNIT
# nobody must be able to read the env through systemd only (root reads it), so nothing else to do

# menu command: type  ambervoice  to see the keys
curl -fsSL "$REPO_RAW/ambervoice" -o /usr/local/bin/ambervoice 2>/dev/null && chmod +x /usr/local/bin/ambervoice || true

info "LiveKit server (Docker)"
docker rm -f amber-livekit >/dev/null 2>&1 || true
docker pull "$LIVEKIT_IMAGE"
docker run -d --name amber-livekit --restart unless-stopped --network host \
  -v "$CONF_DIR/livekit.yaml:/livekit.yaml:ro" \
  "$LIVEKIT_IMAGE" --config /livekit.yaml >/dev/null

info "Caddy (HTTPS for $DOMAIN)"
# certificate: gomux is stopped for a few seconds to free port 80 (also at each renewal)
cat > /usr/local/bin/amber-cert-deploy <<HOOK
#!/bin/sh
install -d -o caddy -g caddy -m 700 /etc/caddy/certs
install -o caddy -g caddy -m 600 /etc/letsencrypt/live/$DOMAIN/fullchain.pem /etc/caddy/certs/amber.crt
install -o caddy -g caddy -m 600 /etc/letsencrypt/live/$DOMAIN/privkey.pem /etc/caddy/certs/amber.key
systemctl restart caddy || true
HOOK
chmod 755 /usr/local/bin/amber-cert-deploy

cat > /etc/caddy/Caddyfile <<CADDY
{
    auto_https disable_redirects
}

https://$DOMAIN:8443 {
    tls /etc/caddy/certs/amber.crt /etc/caddy/certs/amber.key
    handle /api/* {
        reverse_proxy 127.0.0.1:8787
    }
    handle {
        reverse_proxy 127.0.0.1:7880
    }
}
CADDY

certbot certonly --standalone -d "$DOMAIN" --non-interactive --agree-tos \
  --register-unsafely-without-email --keep-until-expiring \
  --pre-hook "systemctl stop gomux || true" \
  --post-hook "systemctl start gomux || true" \
  --deploy-hook /usr/local/bin/amber-cert-deploy
/usr/local/bin/amber-cert-deploy

systemctl daemon-reload
systemctl enable --now amber-voice
systemctl restart amber-voice
systemctl enable caddy
systemctl restart caddy

if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  info "Opening firewall (ufw)"
  ufw allow 8443/tcp; ufw allow 8880/tcp; ufw allow 8880/udp
fi

sleep 3
if curl -fsS "http://127.0.0.1:8787/api/health" >/dev/null; then
  echo; info "DONE"
else
  red "Token server did not answer. Check: journalctl -u amber-voice -n 50"
fi

cat <<OUT

  Voice server URL (put this in the app, VoiceConfig.kt):

      https://$DOMAIN:8443

  Admin key (keep secret):  $ADMIN_KEY

  If you use a cloud firewall / security group, open:
      8443/tcp  8880/tcp  8880/udp

  Check it:   curl https://$DOMAIN:8443/api/health
  Logs:       journalctl -u amber-voice -f      |   docker logs -f amber-livekit
  Admin: in the app long-press the "Rooms" title and type the Admin key. See README.md
  Remove:     sudo bash install.sh --uninstall

OUT
