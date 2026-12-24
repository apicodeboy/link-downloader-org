#!/usr/bin/env bash
# =============================================================================
# Install and control the LinkDownloader remote MCP server on the VPS.
#
#   sudo bash manage.sh check        read-only report; changes nothing
#   sudo bash manage.sh install      STAGING: own user, own Python, port 127.0.0.1:8011.
#                                    Not reachable from the internet. Website untouched.
#   sudo bash manage.sh add-user webby     create your sign-in, prints the passphrase once
#   sudo bash manage.sh activate     PRODUCTION: turns on file links and adds the public
#                                    /mcp address to the site's Nginx config
#   sudo bash manage.sh deactivate   removes the public address again; website keeps running
#   sudo bash manage.sh rollback     previous MCP version
#   sudo bash manage.sh uninstall    removes the service (add --purge to delete accounts too)
#
# Safe by design: it only creates things named linkdownloader-mcp, adds one include line to
# this site's own config after a backup, tests with `nginx -t`, and undoes itself on failure.
# Re-running any command is safe.
# =============================================================================
set -euo pipefail
export LC_ALL=C

NAME=linkdownloader-mcp
APP=/opt/$NAME
ETC=/etc/$NAME
ENVF=$ETC/remote.env
STATE=/var/lib/$NAME-remote
UNIT=/etc/systemd/system/$NAME.service
LIMITS=/etc/nginx/conf.d/$NAME-limits.conf
SNIPPET=/etc/nginx/snippets/$NAME.conf
INCLUDE="include $SNIPPET;"
SITE_ENV=/etc/video-downloader/video-downloader.env
SHARED=/opt/video-downloader/shared
KEEP=3
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "$HERE/../../backend" && pwd)"

say() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARNING:\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mSTOP:\033[0m %s\n' "$*" >&2; exit 1; }
envget() { { grep -E "^$2=" "$1" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"'"'"; } || true; }
port_owner() { { ss -tlnpH "sport = :$1" 2>/dev/null | grep -oE 'users:\(\("[^"]+' | cut -d'"' -f2 | head -1; } || true; }

[ "$(id -u)" -eq 0 ] || die "Run with sudo."
[ -f "$SITE_ENV" ] || die "$SITE_ENV not found. Is LinkDownloader installed on this server?"
DOMAIN="$(envget "$SITE_ENV" VD_DOMAIN)"
API_PORT="$(envget "$SITE_ENV" VD_API_PORT)"
[[ "$DOMAIN" =~ ^[a-z0-9.-]+$ && "$API_PORT" =~ ^[0-9]+$ ]] || die "VD_DOMAIN or VD_API_PORT is missing in $SITE_ENV."
MCP_PORT="$(envget "$ENVF" MCP_PORT)"; MCP_PORT="${MCP_PORT:-${PORT:-8011}}"
[[ "$MCP_PORT" =~ ^[0-9]{4,5}$ ]] || die "Bad port: $MCP_PORT"
SITE=/etc/nginx/sites-available/video-downloader.conf
[ -f "$SITE" ] || SITE=/etc/nginx/conf.d/video-downloader.conf

wait_ok() {  # wait_ok URL PATTERN
  for _ in $(seq 1 30); do
    [[ "$(curl -fsS --max-time 5 "$1" 2>/dev/null || true)" == *"$2"* ]] && return 0
    sleep 1
  done
  return 1
}
mcp_ok() { wait_ok "http://127.0.0.1:$MCP_PORT/healthz" '"status":"ok"'; }
site_ok() { wait_ok "http://127.0.0.1:$API_PORT/api/health" '"database":true'; }

# ------------------------------------------------------------------ check
cmd_check() {
  say "Server"
  . /etc/os-release; echo "$PRETTY_NAME, $(nproc) CPU, load $(cut -d' ' -f1-3 /proc/loadavg)"
  free -h | sed -n 1,2p; df -h /opt | tail -1 | awk '{print "Disk: "$4" free of "$2}'
  say "Website"
  echo "Domain:   $DOMAIN"
  echo "Release:  $(cat /opt/video-downloader/current/VERSION 2>/dev/null || echo unknown)  ($(basename "$(readlink -f /opt/video-downloader/current)"))"
  systemctl list-units 'video-downloader-*' --no-pager --no-legend --plain 2>/dev/null | awk '{print "  "$1" "$3"/"$4}'
  echo "Health:   $(curl -fsS --max-time 10 "http://127.0.0.1:$API_PORT/api/health" 2>/dev/null || echo 'NO ANSWER')"
  if [ -f /opt/video-downloader/current/backend/app/routers/mcp_handoff.py ]; then
    echo "File links: supported by the deployed release ($([ -n "$(envget "$SITE_ENV" MCP_HANDOFF_KEY)" ] && echo 'on' || echo 'off'))"
  else
    echo "File links: NOT in the deployed release. Deploy the merged branch first."
  fi
  say "Nginx and certificate"
  nginx -t 2>&1 | tail -2
  echo "Site file: $SITE"; grep -nE '^\s*(listen|server_name|ssl_certificate |include)' "$SITE" || true
  local pem=/etc/letsencrypt/live/$DOMAIN/fullchain.pem
  [ -f "$pem" ] && echo "Certificate valid until: $(openssl x509 -enddate -noout -in "$pem" | cut -d= -f2)"
  grep -qF "$INCLUDE" "$SITE" && echo "Public /mcp: ON" || echo "Public /mcp: off"
  say "MCP service"
  local owner; owner="$(port_owner "$MCP_PORT")"
  if systemctl is-active --quiet "$NAME"; then echo "Running on 127.0.0.1:$MCP_PORT, version $(basename "$(readlink -f "$APP/current")")"
  elif [ -n "$owner" ]; then warn "Port $MCP_PORT is used by '$owner'. Install with: PORT=8021 bash manage.sh install"
  else echo "Not running. Port $MCP_PORT is free."; fi
  say "Nothing was changed."
}

# ------------------------------------------------------------------ install (staging)
make_venv() {  # make_venv DIR
  if [ -x "$SHARED/bin/uv" ]; then
    UV_PYTHON_INSTALL_DIR="$SHARED/python" UV_CACHE_DIR=/var/cache/$NAME/uv "$SHARED/bin/uv" venv --quiet --python 3.12 "$1/venv"
    UV_CACHE_DIR=/var/cache/$NAME/uv "$SHARED/bin/uv" pip install --quiet --require-hashes --python "$1/venv/bin/python" -r "$1/mcp_bridge/requirements.txt"
  else
    die "The site's Python tools are missing ($SHARED/bin/uv)."
  fi
}

cmd_install() {
  local owner; owner="$(port_owner "$MCP_PORT")"
  if [ -n "$owner" ] && ! systemctl is-active --quiet "$NAME"; then die "Port $MCP_PORT is used by '$owner'. Try: PORT=8021 bash manage.sh install"; fi
  site_ok || die "The website's API isn't healthy. Fix that first; nothing was changed."
  if ! id "$NAME" >/dev/null 2>&1; then
    say "Creating the service user"
    useradd --system --home-dir "$STATE" --no-create-home --shell /usr/sbin/nologin "$NAME"
  fi
  local rel dest prev
  rel="$(date +%Y%m%d-%H%M%S)"; dest="$APP/releases/$rel"; prev="$(readlink -f "$APP/current" 2>/dev/null || true)"
  say "Installing version $rel"
  install -d -m 0755 "$APP" "$APP/releases" "$dest" "$dest/mcp_bridge" "/var/cache/$NAME"
  install -m 0644 "$SRC"/mcp_bridge/*.py "$SRC"/mcp_bridge/requirements.txt "$dest/mcp_bridge/"
  make_venv "$dest"
  chown -R root:root "$dest"; chmod -R go-w "$dest"
  install -d -m 0750 -o root -g "$NAME" "$ETC"
  install -d -m 0700 -o "$NAME" -g "$NAME" "$STATE"
  if [ ! -f "$ENVF" ]; then
    say "Writing settings with a new random key"
    local key; key="$(envget "$SITE_ENV" MCP_HANDOFF_KEY)"; key="${key:-$(openssl rand -hex 32)}"
    ( umask 077
      sed -e "s|^MCP_PUBLIC_URL=.*|MCP_PUBLIC_URL=https://$DOMAIN|" -e "s|^MCP_PORT=.*|MCP_PORT=$MCP_PORT|" \
          -e "s|^LINKDOWNLOADER_LOOPBACK=.*|LINKDOWNLOADER_LOOPBACK=http://127.0.0.1:$API_PORT|" "$HERE/remote.env.example" > "$ENVF.new"
      printf '%s\n' "$key" | python3 -c 'import sys,pathlib; p=pathlib.Path(sys.argv[1]); k=sys.stdin.read().strip(); p.write_text(p.read_text().replace("\nMCP_HANDOFF_KEY=\n", f"\nMCP_HANDOFF_KEY={k}\n"))' "$ENVF.new" )
    chown root:"$NAME" "$ENVF.new"; chmod 0640 "$ENVF.new"; mv "$ENVF.new" "$ENVF"
  fi
  install -m 0644 "$HERE/$NAME.service" "$UNIT"
  ln -sfn "$dest" "$APP/current.new"; mv -Tf "$APP/current.new" "$APP/current"
  systemctl daemon-reload; systemctl enable --quiet "$NAME"; systemctl restart "$NAME"
  if ! mcp_ok; then
    journalctl -u "$NAME" -n 30 --no-pager || true
    if [ -n "$prev" ] && [ -d "$prev" ]; then
      ln -sfn "$prev" "$APP/current.new"; mv -Tf "$APP/current.new" "$APP/current"; systemctl restart "$NAME"
      die "The new version didn't start. The previous one is running again."
    fi
    systemctl disable --now --quiet "$NAME"; die "The service didn't start, so it was switched off. The website is unaffected."
  fi
  local cimd=true
  run_admin check-apps || cimd=false
  if [ "$(envget "$ENVF" MCP_ENABLE_CIMD)" != "$cimd" ]; then
    sed -i "s/^MCP_ENABLE_CIMD=.*/MCP_ENABLE_CIMD=$cimd/" "$ENVF"
    systemctl restart "$NAME"; mcp_ok || die "The service didn't come back: journalctl -u $NAME"
  fi
  ls -1d "$APP"/releases/*/ | sed 's:/$::' | sort -r | tail -n +$((KEEP + 1)) | while read -r old; do
    [ "$old" = "$(readlink -f "$APP/current")" ] || [ "$old" = "$prev" ] || rm -rf -- "${APP:?}/releases/$(basename "$old")"
  done
  cmd_selftest
  say "Installed. It listens on 127.0.0.1:$MCP_PORT only; the internet can't reach it until 'activate'."
}

cmd_selftest() {
  say "Checking the service from inside the server"
  local b="http://127.0.0.1:$MCP_PORT" code
  code="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Host: $DOMAIN" -H 'Content-Type: application/json' -d '{}' "$b/mcp")"
  [ "$code" = 401 ] || die "/mcp answered $code without a token; expected 401."
  [[ "$(curl -fsS -H "Host: $DOMAIN" "$b/.well-known/oauth-protected-resource/mcp")" == *"\"https://$DOMAIN/mcp\""* ]] || die "Sign-in discovery is wrong."
  [[ "$(curl -fsS -H "Host: $DOMAIN" "$b/.well-known/oauth-authorization-server")" == *S256* ]] || die "Sign-in metadata is wrong."
  [ "$(ss -tlnH "sport = :$MCP_PORT" | awk '{print $4}' | sort -u)" = "127.0.0.1:$MCP_PORT" ] || die "Port $MCP_PORT is not limited to this server."
  echo "Refuses callers without a token: yes. Sign-in discovery: ok. Loopback only: yes."
}

run_admin() {
  [ -x "$APP/current/venv/bin/python" ] || die "Install first."
  systemd-run --quiet --wait --pipe --collect --uid="$NAME" --gid="$NAME" -p EnvironmentFile="$ENVF" \
    -p WorkingDirectory="$APP/current" -p UMask=0077 "$APP/current/venv/bin/python" -m mcp_bridge.admin "$@"
}

# ------------------------------------------------------------------ activate / deactivate
edit_site() {  # edit_site add|remove : one include line in the HTTPS server block for $DOMAIN
  python3 - "$1" "$SITE" "$DOMAIN" "$INCLUDE" "${ALLOW_HTTP:-0}" <<'PY'
import pathlib, re, sys
action, path, domain, include, allow_http = sys.argv[1:]
p = pathlib.Path(path); text = p.read_text()
lines = [l for l in text.splitlines(keepends=True) if l.strip().split("  #")[0].strip() != include]
if action == "add":
    # Find each top-level "server { ... }" block by counting braces, ignoring comments.
    depth, start, blocks = 0, None, []
    for i, line in enumerate(lines):
        code = line.partition("#")[0]
        if depth == 0 and re.match(r"\s*server\s*\{", code):
            start = i
        depth += code.count("{") - code.count("}")
        if depth == 0 and start is not None:
            blocks.append((start, i)); start = None
    def names(b): return {n for l in lines[b[0]:b[1]] for m in re.findall(r"^\s*server_name\s+([^;]+);", l.partition("#")[0]) for n in m.split()}
    def tls(b): return any(re.match(r"\s*listen\s+[^;]*\b443\b[^;]*ssl", l.partition("#")[0]) for l in lines[b[0]:b[1]])
    ours = [b for b in blocks if domain in names(b)]
    target = [b for b in ours if tls(b)] or (ours if allow_http == "1" else [])
    if len(target) != 1:
        sys.exit(f"Expected exactly one HTTPS server block for {domain} in {path}, found {len(target)}.")
    at = next(i for i in range(*target[0]) if re.match(r"\s*server_name\s", lines[i].partition("#")[0]))
    lines.insert(at + 1, f"    {include}\n")
new = "".join(lines)
if new != text:
    p.write_text(new)
PY
}

set_site_env() {  # set_site_env KEY VALUE (value via stdin, so it never shows in the process list)
  python3 -c '
import os, pathlib, stat, sys, tempfile
p, key, value = pathlib.Path(sys.argv[1]), sys.argv[2], sys.stdin.read().strip()
old = p.read_text(); lines = [l for l in old.splitlines() if not l.startswith(key + "=")]
if value: lines.append(f"{key}={value}")
new = "\n".join(lines) + "\n"
if new != old:
    st = p.stat()
    with tempfile.NamedTemporaryFile("w", dir=p.parent, delete=False) as t:
        t.write(new); t.flush(); os.fchown(t.fileno(), st.st_uid, st.st_gid); os.fchmod(t.fileno(), stat.S_IMODE(st.st_mode))
    os.replace(t.name, p); print("changed")
' "$SITE_ENV" "$1"
}

remove_public() {
  edit_site remove
  rm -f -- "$SNIPPET" "$LIMITS"
}

cmd_activate() {
  systemctl is-active --quiet "$NAME" && mcp_ok || die "Install first (and make sure the service runs)."
  [ -f /opt/video-downloader/current/backend/app/routers/mcp_handoff.py ] \
    || die "The deployed website release can't create file links yet. Merge and deploy the branch first."
  nginx -t >/dev/null 2>&1 || die "Nginx already fails 'nginx -t'. Fix that first; nothing was changed."
  if [[ "$(run_admin list)" != *" active "* ]]; then
    warn "No account exists yet, so nobody can sign in. Next: sudo bash manage.sh add-user <name>"
  fi

  local stamp; stamp="$(date +%Y%m%d-%H%M%S)"
  install -d -m 0700 "$ETC/backups"
  cp -p "$SITE" "$ETC/backups/nginx-site-$stamp.conf"
  cp -p "$SITE_ENV" "$ETC/backups/video-downloader-$stamp.env"

  say "Turning on private file links in the website's API"
  local changed
  changed="$(envget "$ENVF" MCP_HANDOFF_KEY | set_site_env MCP_HANDOFF_KEY)"
  changed+="$(printf 'https://%s' "$DOMAIN" | set_site_env MCP_HANDOFF_ORIGIN)"
  if [ -n "$changed" ]; then
    systemctl restart video-downloader-api   # a second or two; running downloads continue in the workers
    if ! site_ok; then
      cp -p "$ETC/backups/video-downloader-$stamp.env" "$SITE_ENV"; systemctl restart video-downloader-api
      die "The website's API didn't come back, so its settings were restored."
    fi
  fi

  say "Adding the public address to Nginx"
  install -d -m 0755 /etc/nginx/snippets
  install -m 0644 "$HERE/nginx-limits.conf" "$LIMITS"
  local tmp; tmp="$(mktemp)"
  sed -e "s|__DOMAIN__|$DOMAIN|g" -e "s|__MCP_PORT__|$MCP_PORT|g" -e "s|__API_PORT__|$API_PORT|g" "$HERE/nginx-locations.conf" > "$tmp"
  if grep -qE '^\s*location[^#]*/api/mcp-handoff/' "$SITE"; then sed -i '/^# >>> handoff/,/^# <<< handoff/d' "$tmp"; fi
  install -m 0644 "$tmp" "$SNIPPET"; rm -f "$tmp"
  if ! edit_site add || ! nginx -t 2>"$ETC/backups/nginx-test.log"; then
    cat "$ETC/backups/nginx-test.log" 2>/dev/null || true
    cp -p "$ETC/backups/nginx-site-$stamp.conf" "$SITE"; rm -f -- "$SNIPPET" "$LIMITS"
    nginx -t >/dev/null 2>&1 || warn "Check Nginx by hand: nginx -t"
    die "Nginx didn't accept the change, so it was undone. Nothing was reloaded."
  fi
  systemctl reload nginx
  sleep 1
  local scheme=https port=443; [ "${ALLOW_HTTP:-0}" = 1 ] && { scheme=http; port=80; }
  local at=(--resolve "$DOMAIN:$port:127.0.0.1" --max-time 15) code
  code="$(curl -s -o /dev/null -w '%{http_code}' "${at[@]}" -X POST -H 'Content-Type: application/json' -d '{}' "$scheme://$DOMAIN/mcp" || true)"
  if [ "$code" != 401 ] || [[ "$(curl -fsS "${at[@]}" "$scheme://$DOMAIN/api/health" || true)" != *'"database":true'* ]] \
     || [[ "$(curl -fsS "${at[@]}" "$scheme://$DOMAIN/.well-known/oauth-protected-resource/mcp" || true)" != *authorization_servers* ]]; then
    remove_public; nginx -t && systemctl reload nginx
    die "The public check failed (/mcp answered ${code:-nothing}), so the address was removed again."
  fi
  say "Live: $scheme://$DOMAIN/mcp"
  echo "Undo at any time: sudo bash manage.sh deactivate"
}

cmd_deactivate() {
  cp -p "$SITE" "$SITE.before-mcp-removal"; edit_site remove
  if ! nginx -t 2>/dev/null; then cp -p "$SITE.before-mcp-removal" "$SITE"; rm -f "$SITE.before-mcp-removal"; die "Nginx didn't accept the change, so it was undone."; fi
  rm -f -- "$SITE.before-mcp-removal" "$SNIPPET" "$LIMITS"
  systemctl reload nginx
  local a b
  a="$(printf '' | set_site_env MCP_HANDOFF_KEY)"; b="$(printf '' | set_site_env MCP_HANDOFF_ORIGIN)"
  if [ -n "$a$b" ]; then systemctl restart video-downloader-api; site_ok || die "Check the website: journalctl -u video-downloader-api"; fi
  say "The public MCP address and file links are off. The website is running."
}

cmd_rollback() {
  local cur prev
  cur="$(readlink -f "$APP/current")"
  prev="$(ls -1d "$APP"/releases/*/ 2>/dev/null | sed 's:/$::' | sort | grep -B1 -xF "$cur" | head -1)"
  [ -n "$prev" ] && [ "$prev" != "$cur" ] || die "There is no earlier version."
  ln -sfn "$prev" "$APP/current.new"; mv -Tf "$APP/current.new" "$APP/current"
  systemctl restart "$NAME"; mcp_ok || die "The earlier version didn't start: journalctl -u $NAME"
  say "Running version $(basename "$prev")"
}

cmd_uninstall() {
  if grep -qF "$INCLUDE" "$SITE"; then cmd_deactivate; fi
  systemctl disable --now --quiet "$NAME" 2>/dev/null || true
  rm -f -- "$UNIT"; systemctl daemon-reload
  rm -rf -- "${APP:?}" "/var/cache/$NAME"
  if [ "${1:-}" = --purge ]; then rm -rf -- "${STATE:?}" "${ETC:?}"; userdel "$NAME" 2>/dev/null || true; say "Removed, including accounts and settings."
  else say "Removed. Accounts and settings are kept in $STATE and $ETC."; fi
}

case "${1:-}" in
  check|install|selftest|activate|deactivate|rollback) "cmd_$1" ;;
  uninstall) cmd_uninstall "${2:-}" ;;
  add-user) run_admin add "${2:?give a name}" ;;
  new-passphrase) run_admin passphrase "${2:?give a name}" ;;
  sign-out|disable|enable) run_admin "$1" "${2:?give a name}" ;;
  users) run_admin list ;;
  *) sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
