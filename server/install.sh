#!/usr/bin/env bash
# Installs the UpDown Suporte server as a systemd service on a Debian/Ubuntu LXC (Proxmox). Run as root, re-run to update.
#   Inside the container:      ./install.sh
#   On the Proxmox host Shell: ./install.sh <CTID>   (copies this folder into the CT, installs there, forwards the port)
set -euo pipefail
DIR=$(cd "$(dirname "$0")" && pwd)
cd "$DIR"

if command -v pct >/dev/null; then
  CT=${1:-}
  [ -n "$CT" ] || { echo "Uso no host Proxmox: $0 <CTID>"; pct list; exit 1; }
  pct status "$CT" | grep -q running || pct start "$CT"
  DEST=/opt/updown-suporte
  # secrets/data live only in the CT: never copied over it
  tar -C "$DIR" -cz --exclude=node_modules --exclude=config.json --exclude=tls --exclude='data.json*' --exclude='chamados.db*' --exclude=updates . \
    | pct exec "$CT" -- bash -c "mkdir -p $DEST && tar -xz -C $DEST"
  pct exec "$CT" -- bash "$DEST/install.sh"

  CFG=$(pct exec "$CT" -- cat "$DEST/config.json")
  num() { grep -o "\"$1\": *[0-9]*" <<<"$CFG" | grep -o '[0-9]*$' || true; }
  CTPORT=$(num port); CTPORT=${CTPORT:-48080}
  PORT=$(num publicPort); PORT=${PORT:-$CTPORT}
  HOST=$(grep -o '"publicHost": *"[^"]*"' <<<"$CFG" | cut -d'"' -f4 || true)
  CTIP=$(pct exec "$CT" -- hostname -I | awk '{print $1}')
  WAN=$(ip route get 1.1.1.1 | grep -o 'dev [^ ]*' | cut -d' ' -f2)
  if [ "$CTIP" = "$HOST" ]; then
    echo ">> O container já tem o IP público $HOST: nenhum redirecionamento necessário."
    exit 0
  fi
  # shortcut: CT IP is baked in at install time; re-run this script if the CT gets a new IP (or give it a static one)
  cat > /usr/local/sbin/updown-forward <<FWD
#!/bin/sh
# UpDown Suporte: forwards TCP $PORT arriving on $WAN to CT $CT ($CTIP:$CTPORT). Written by install.sh.
sysctl -qw net.ipv4.ip_forward=1
iptables -t nat -C PREROUTING -i $WAN -p tcp --dport $PORT -j DNAT --to-destination $CTIP:$CTPORT 2>/dev/null \\
  || iptables -t nat -A PREROUTING -i $WAN -p tcp --dport $PORT -j DNAT --to-destination $CTIP:$CTPORT
iptables -C FORWARD -p tcp -d $CTIP --dport $CTPORT -j ACCEPT 2>/dev/null \\
  || iptables -I FORWARD -p tcp -d $CTIP --dport $CTPORT -j ACCEPT
FWD
  chmod 755 /usr/local/sbin/updown-forward
  cat > /etc/systemd/system/updown-forward.service <<UNIT
[Unit]
Description=UpDown Suporte: redirecionamento da porta $PORT para o CT $CT
After=network-online.target pve-firewall.service
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/updown-forward

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable updown-forward >/dev/null
  systemctl restart updown-forward
  echo ">> Porta TCP $PORT ($WAN) -> CT $CT $CTIP:$CTPORT (ativo e persistente no boot)."
  echo ">> Painel: https://${HOST:-IP-PUBLICO}:$PORT  (Máquinas > Baixar config.json dos apps)"
  exit 0
fi

# the service user cannot enter /root, so the server always lives in /opt/updown-suporte
DEST=/opt/updown-suporte
if [ "$DIR" != "$DEST" ]; then
  [ -n "${1:-}" ] && echo ">> Aviso: comando 'pct' não encontrado — esta máquina não é o host Proxmox; instalando aqui mesmo, sem redirecionamento de porta."
  mkdir -p "$DEST"
  tar -C "$DIR" -c --exclude=node_modules --exclude=config.json --exclude=tls --exclude='data.json*' --exclude='chamados.db*' --exclude=updates . | tar -x -C "$DEST"
  for f in config.json tls data.json chamados.db updates; do [ -e "$DIR/$f" ] && [ ! -e "$DEST/$f" ] && cp -a "$DIR/$f" "$DEST/"; done
  exec bash "$DEST/install.sh"
fi

if ! command -v node >/dev/null || ! node -e 'require("node:sqlite")' 2>/dev/null; then  # needs Node 22.13+ (built-in SQLite)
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
san() { [[ $1 =~ ^[0-9.]+$ ]] && echo "IP:$1" || echo "DNS:$1"; }
if [ -n "$HOST" ]; then
  # tls/ca.pem = self-signed root the apps pin (config.json "cert"); tls/cert.pem = server cert it signs
  mkdir -p tls
  if [ ! -f tls/ca.pem ] && [ -f tls/cert.pem ]; then
    # older installs pinned the server cert itself: it becomes the root, so installed apps keep trusting it
    mv tls/cert.pem tls/ca.pem; mv tls/key.pem tls/ca.key
  fi
  if [ ! -f tls/ca.pem ]; then
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=UpDown Suporte" \
      -keyout tls/ca.key -out tls/ca.pem 2>/dev/null
  fi
  # names the server cert must cover: publicHost plus every name the root already had (old IP config.json files)
  NAMES=$( (openssl x509 -in tls/ca.pem -noout -ext subjectAltName 2>/dev/null | tail -n +2 | tr ',' '\n' \
    | sed 's/^ *//; s/IP Address:/IP:/'; san "$HOST") | grep -E '^(IP|DNS):' | sort -u | paste -sd, -)
  if ! openssl x509 -in tls/cert.pem -noout -ext subjectAltName 2>/dev/null | grep -qF "$HOST"; then
    openssl req -new -newkey rsa:2048 -nodes -subj "/CN=$HOST" -keyout tls/key.pem -out tls/cert.csr 2>/dev/null
    openssl x509 -req -in tls/cert.csr -CA tls/ca.pem -CAkey tls/ca.key -CAcreateserial -days 3650 \
      -extfile <(echo "subjectAltName=$NAMES") -out tls/cert.pem 2>/dev/null
    cat tls/ca.pem >> tls/cert.pem; rm -f tls/cert.csr
    echo ">> Certificado HTTPS emitido para: $NAMES"
  fi
  chmod 600 tls/key.pem tls/ca.key
fi
[ -f tls/ca.pem ] && cp tls/ca.pem public/server.cer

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
echo ">> Pronto. Painel: https://${HOST:-IP}:$PORT  (Máquinas > Baixar config.json dos apps)"
echo ">> O redirecionamento da porta é feito rodando este script no Shell do host Proxmox: ./install.sh <CTID>"
