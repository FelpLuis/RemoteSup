#!/usr/bin/env bash
# Installs the UpDown Suporte server as a systemd service on a Debian/Ubuntu LXC (Proxmox). Run as root, re-run to update.
set -euo pipefail
DIR=$(cd "$(dirname "$0")" && pwd)
cd "$DIR"

if ! command -v node >/dev/null || [ "$(node -p 'process.versions.node.split(".")[0]')" -lt 18 ]; then
  apt-get update -q && apt-get install -y -q curl ca-certificates
  curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
  apt-get install -y -q nodejs
fi
command -v openssl >/dev/null || apt-get install -y -q openssl
npm ci --omit=dev

if [ ! -f config.json ]; then
  cp config.example.json config.json
  # random secrets instead of the example placeholders
  KEY=$(openssl rand -hex 24); PASS=$(openssl rand -base64 12)
  sed -i "s/TROQUE-por-uma-chave-longa/$KEY/; s#TROQUE-senha-inicial-do-admin#$PASS#" config.json
  echo ">> Chave de registro dos agentes (enrollKey): $KEY"
  echo ">> Login inicial do painel: admin / $PASS"
fi

HOST=$(node -p "require('./config.json').publicHost || ''")
PORT=$(node -p "require('./config.json').port || 48080")
if [ -n "$HOST" ] && [ ! -f tls/cert.pem ]; then
  # self-signed cert for the public IP; apps trust it through server.cer
  mkdir -p tls
  if [[ $HOST =~ ^[0-9.]+$ ]]; then SAN="IP:$HOST"; else SAN="DNS:$HOST"; fi
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=UpDown Suporte" \
    -addext "subjectAltName=$SAN" -keyout tls/key.pem -out tls/cert.pem 2>/dev/null
  chmod 600 tls/key.pem
fi
[ -f tls/cert.pem ] && cp tls/cert.pem public/server.cer

id updown >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin updown
chown -R updown "$DIR"

cat > /etc/systemd/system/updown-suporte.service <<UNIT
[Unit]
Description=UpDown Suporte (painel, API e relay de acesso remoto)
After=network-online.target
Wants=network-online.target

[Service]
User=updown
WorkingDirectory=$DIR
ExecStart=$(command -v node) $DIR/server.js
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable updown-suporte >/dev/null
systemctl restart updown-suporte
sleep 2
systemctl --no-pager --lines=5 status updown-suporte
echo ">> Pronto. Redirecione a porta TCP $PORT do IP público para este container."
echo ">> Painel: https://${HOST:-IP}:$PORT   |   certificado para os apps: https://${HOST:-IP}:$PORT/server.cer"
