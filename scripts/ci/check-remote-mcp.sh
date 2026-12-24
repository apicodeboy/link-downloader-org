#!/usr/bin/env bash
# CI only, on a throwaway machine: takes the remote MCP server through its whole life with the
# same script and files used on the VPS.   check-remote-mcp.sh DOMAIN [video link]
set -euo pipefail
D="$1"; LINK="${2:-}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SITE=/etc/nginx/sites-available/video-downloader.conf
M=(sudo bash "$ROOT/deploy/remote-mcp/manage.sh")
code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }

if ! grep -q 'listen 443 ssl' "$SITE"; then
  echo "== HTTPS with our own test certificate, laid out the way Certbot does it"
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -keyout /tmp/t.key -out /tmp/t.crt -subj "/CN=$D" -addext "subjectAltName=DNS:$D" 2>/dev/null
  sudo install -m 0600 /tmp/t.key /etc/ssl/private/t.key
  sudo install -m 0644 /tmp/t.crt /etc/ssl/certs/t.crt
  sudo cp /tmp/t.crt /usr/local/share/ca-certificates/ci-test.crt && sudo update-ca-certificates >/dev/null
  sudo sed -i -e 's|^\( *\)listen 80;|\1listen 443 ssl; ssl_certificate /etc/ssl/certs/t.crt; ssl_certificate_key /etc/ssl/private/t.key;|' \
              -e 's|^\( *\)listen \[::\]:80;|\1listen [::]:443 ssl;|' "$SITE"
  printf 'server {\n    listen 80;\n    server_name %s;\n    return 301 https://$host$request_uri;\n}\n' "$D" | sudo tee -a "$SITE" >/dev/null
  sudo nginx -t 2>/dev/null && sudo systemctl reload nginx
  echo "127.0.0.1 $D" | sudo tee -a /etc/hosts >/dev/null
fi
sudo cp "$SITE" /tmp/site.before
sleep 1

echo "== check (changes nothing)"; "${M[@]}" check
echo "== install = staging: running, but not public"; "${M[@]}" install
[ "$(code -X POST "https://$D/mcp")" = 404 ]
sudo cmp "$SITE" /tmp/site.before
"${M[@]}" add-user webby | tee /tmp/account | sed 's/^Passphrase: .*/Passphrase: (hidden)/'
MCP_PASSPHRASE="$(sed -n 's/^Passphrase: //p' /tmp/account)"; export MCP_PASSPHRASE
echo "== the service can't read the website's data or settings, and runs unprivileged"
pid="$(systemctl show -p MainPID --value linkdownloader-mcp)"
[ "$(ps -o user= -p "$pid" | tr -d ' ')" != root ]
if sudo -u linkdownloader-mcp cat /etc/video-downloader/video-downloader.env 2>/dev/null; then echo "leak"; exit 1; fi
systemd-analyze security linkdownloader-mcp --no-pager | tail -1

echo "== activate = public"; "${M[@]}" activate
"${M[@]}" activate | tail -2   # running it twice is harmless
[ "$(grep -c 'snippets/linkdownloader-mcp.conf' "$SITE")" = 1 ]
[ "$(code -X POST "https://$D/mcp")" = 401 ]
[ "$(code "https://$D/healthz")" = 404 ]
export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
sudo chmod -R a+rX /opt/linkdownloader-mcp
E2E=(env PYTHONPATH="$ROOT/backend" /opt/linkdownloader-mcp/current/venv/bin/python -m tests_mcp.e2e "https://$D/mcp" webby)
(cd "$ROOT/backend" && "${E2E[@]}" ${LINK:+"$LINK"})

echo "== survives a crash, a restart and an update; sign-ins are kept"
sudo kill -9 "$pid"; sleep 6; systemctl is-active linkdownloader-mcp
"${M[@]}" users
"${M[@]}" install | tail -1
[ "$("${M[@]}" users | grep -c -- '->')" = 2 ]
"${M[@]}" rollback
(cd "$ROOT/backend" && "${E2E[@]}" >/dev/null) && echo "works after the rollback"
systemctl show linkdownloader-mcp -p MemoryCurrent -p CPUUsageNSec
if sudo journalctl -u linkdownloader-mcp --no-pager | grep -F -e "$MCP_PASSPHRASE" -e 'Bearer '; then echo "secret in the log"; exit 1; fi

echo "== deactivate and uninstall leave the website as it was"
"${M[@]}" deactivate
[ "$(code -X POST "https://$D/mcp")" = 404 ]
sudo cmp "$SITE" /tmp/site.before && echo "the Nginx file is byte for byte the same"
"${M[@]}" uninstall --purge
curl -fsS "https://$D/api/health"; echo
[ ! -e /opt/linkdownloader-mcp ] && [ ! -e /var/lib/linkdownloader-mcp-remote ] && ! systemctl is-active --quiet linkdownloader-mcp
echo "REMOTE MCP LIFECYCLE: PASS"
