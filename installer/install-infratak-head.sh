#!/bin/bash
# TAK Database Manager (TDBM) @VERSION@: adds it to infra-TAK's Marketplace.
#
#   sudo bash install-tdbm-infratak-@VERSION@.sh              checks first, shows what it will do, asks once
#   sudo bash install-tdbm-infratak-@VERSION@.sh --uninstall  takes it out of infra-TAK's console again
#
# Tried on infra-TAK @TRIED@. On any other version it first checks that the module still
# fits, and stops with nothing changed if it doesn't.
# After it, press Deploy on the TAK Database Manager page in infra-TAK's Marketplace.
#
# If TDBM is already on this server from its own installer, its data is copied over and that install is put
# aside. This file deletes nothing: what it replaces or takes out goes into its backup folder.
set -euo pipefail
umask 022

VERSION='@VERSION@'
NAME='TAK Database Manager'
PRODUCT='TDBM'
KEY='tdbm'
LOGO='tdbm-logo.png'
REPO_LINE="GH_REPO = 'SECT0101/TAKDatabaseManager'"
CONTAINER='tdbm'
ENV_NAME='tdbm.env'
SUB='db'
OWN_DIR='/opt/tdbm'      # where TDBM's own installer puts it, with the files it adds elsewhere:
OWN_SITE='/etc/caddy/snippets.d/61-tdbm.caddy'
OWN_UNITS='tdbm-takctl.path tdbm-takctl.service'
OWN_HELPER='/usr/local/sbin/tdbm-takctl'
AK='http://127.0.0.1:9090'
BACKUPS='/root/tdbm-infratak-backup'
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP="$BACKUPS/$STAMP"
LIB="/usr/local/lib/$KEY-infratak"
DROPIN="/etc/systemd/system/takwerx-console.service.d/50-$KEY-module.conf"
MODE="${1:-install}"

say()  { printf '%s\n' "$*"; }
ok()   { printf '  \xe2\x9c\x93 %s\n' "$*"; }
die()  { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run it with sudo: sudo bash $0"
[ "$MODE" = install ] || [ "$MODE" = --uninstall ] || die "unknown option '$MODE'. Use no option, or --uninstall"
for t in docker git curl python3 systemctl base64 tar; do
  command -v "$t" >/dev/null || die "$t is not installed on this server."
done

# --- where infra-TAK lives -------------------------------------------------------------------------------
DIR=$(systemctl show -p WorkingDirectory --value takwerx-console 2>/dev/null || true)
CUSER=$(systemctl show -p User --value takwerx-console 2>/dev/null || true)
[ -n "$DIR" ] && [ -f "$DIR/app.py" ] || die "infra-TAK's console (takwerx-console) wasn't found on this server."
[ -n "$CUSER" ] || CUSER=root
CHOME=$(systemctl show -p Environment --value takwerx-console 2>/dev/null | tr ' ' '\n' | sed -n 's/^HOME=//p' | head -1)
[ -n "$CHOME" ] || CHOME=$(getent passwd "$CUSER" | cut -d: -f6)
[ -n "$CHOME" ] && [ -d "$CHOME" ] || die "the home folder of infra-TAK's console user ($CUSER) wasn't found."
SETTINGS="$DIR/.config/settings.json"
PORT=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("console_port", 5001))' "$SETTINGS" 2>/dev/null || echo 5001)
INSTALL_DIR="$CHOME/$CONTAINER"          # where the module keeps its copy of the app and its data
APP="$DIR/app.py"
OWNER=$(stat -c '%U:%G' "$APP")
FILES="modules/$KEY.py templates/$KEY.html static/logos/$LOGO"

RUN=$STAMP-$$
WORK="/tmp/tdbm-infratak-$RUN"
mkdir -m 700 "$WORK"
trap 'rm -rf "/tmp/tdbm-infratak-$RUN"' EXIT
sed -n '/^__PAYLOAD_BELOW__$/,$p' "$0" | tail -n +2 | base64 -d | tar -xz --no-same-owner -C "$WORK" \
  || die "this file is incomplete. Download it again."

container_dir() { docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$CONTAINER" 2>/dev/null || true; }
setting() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$SETTINGS" "$1" 2>/dev/null || true; }
# aside <file or folder> <name>: moves it into this run's backup folder
aside() { mkdir -p "$BACKUP/taken-out"; mv "$1" "$BACKUP/taken-out/$2"; }

# keep_in: puts the module's files and infratak_hooks.py in $LIB, and has them checked before each start of the
# console, so the module comes back by itself after an infra-TAK update.
keep_in() {
  install -d -m 755 "$LIB" "$(dirname "$DROPIN")"
  local f
  for f in infratak_hooks.py "$KEY.py" "$KEY.html" "$LOGO"; do install -m 644 "$WORK/$f" "$LIB/$f"; done
  printf '%s\n' "# $NAME: puts its lines back in infra-TAK after an infra-TAK update" '[Service]' \
    "ExecStartPre=-/usr/bin/python3 -I $LIB/infratak_hooks.py start app.py" > "$DROPIN"
  rm -f "$DIR/.config/$KEY-module.json"          # what it noted about earlier starts
  systemctl daemon-reload
}
keep_out() {
  rm -f "$DROPIN" "$DIR/.config/$KEY-module.json"; rm -rf "$LIB"; systemctl daemon-reload || true
  rmdir "$(dirname "$DROPIN")" 2>/dev/null || true
}

restart_console() {
  # Returns 0 once the console answers on its port again (up to 5 minutes), 1 if it doesn't.
  local since log code=000
  since=$(date '+%Y-%m-%d %H:%M:%S')
  say "  Restarting the infra-TAK console (it can take a few minutes to answer again)..."
  systemctl restart takwerx-console || true
  for _ in $(seq 100); do
    sleep 3
    code=$(curl -sk --noproxy '*' -o /dev/null -m 5 -w '%{http_code}' "https://127.0.0.1:$PORT/login" 2>/dev/null || true)
    case "$code" in 000) code=$(curl -s --noproxy '*' -o /dev/null -m 5 -w '%{http_code}' "http://127.0.0.1:$PORT/login" 2>/dev/null || true) ;; esac
    case "$code" in 000|502|503) ;; *) break ;; esac
  done
  log=$(journalctl -u takwerx-console --since "$since" --no-pager 2>/dev/null | grep -F "$KEY" || true)
  if grep -iE 'error|traceback|failed' >/dev/null <<<"$log"; then
    say "  The console's log mentions a problem with $NAME:"
    printf '%s\n' "$log" | tail -5 | sed 's/^/    /'
  fi
  case "$code" in 000|502|503) return 1 ;; esac
  ok "The console restarted and is answering"
}

# --- uninstall -------------------------------------------------------------------------------------------
if [ "$MODE" = --uninstall ]; then
  if [ "$(container_dir)" = "$INSTALL_DIR" ] || [ -n "$(setting "${KEY}_enabled")" ]; then
    die "$NAME is still deployed. In infra-TAK, open $NAME and press Remove first, then run this again."
  fi
  if [ -e "$DROPIN" ] || [ -e "$LIB" ]; then keep_out; ok "Took out what puts the module back after an infra-TAK update"; fi
  if grep -qF "# >>> $NAME (Marketplace module)" "$APP"; then
    python3 "$WORK/infratak_hooks.py" remove "$APP" "$WORK/app.py"
    python3 -c 'import ast,sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' "$WORK/app.py" \
      || die "app.py wouldn't read as Python without the $NAME lines. Nothing was changed."
    mkdir -p "$BACKUP"; chmod 700 "$BACKUPS" "$BACKUP"
    cp -p "$APP" "$BACKUP/app.py"
    cat "$WORK/app.py" > "$APP"
    ok "Took the $NAME lines out of $APP"
  else
    ok "$APP has no $NAME lines"
  fi
  mkdir -p "$BACKUP"; chmod 700 "$BACKUPS" "$BACKUP"
  for f in $FILES; do
    if [ -f "$DIR/$f" ]; then aside "$DIR/$f" "$(basename "$f")"; ok "Took out $DIR/$f"; fi
  done
  restart_console || die "the console isn't answering yet. See: journalctl -u takwerx-console -n 50"
  say ""
  say "$NAME is out of infra-TAK's console. Left in place:"
  [ ! -e "$INSTALL_DIR" ] || say "  $INSTALL_DIR (the app's code, and its data in $INSTALL_DIR/data)"
  say "  the copies in $BACKUPS"
  exit 0
fi

# --- checks (nothing is changed here) --------------------------------------------------------------------
say "$NAME ($PRODUCT $VERSION) for infra-TAK. Checking this server..."
ITK=$(sed -nE 's/^VERSION = "([^"]+)".*/\1/p' "$APP" | head -1); ITK=${ITK:-(unknown version)}
# The app.py this run will leave, made on a copy now, so nothing is changed if it doesn't come out right.
STATE=$(python3 "$WORK/infratak_hooks.py" state "$APP")
[ "$STATE" != built-in ] || die "infra-TAK $ITK has $NAME in its Marketplace itself, so this file isn't needed. Nothing was changed."
python3 "$WORK/infratak_hooks.py" apply "$APP" "$WORK/app.py" \
  || die "the $NAME lines don't fit infra-TAK $ITK (the line above says why). Look for a newer $PRODUCT release. Nothing was changed."
case "$STATE" in
  in) ok "infra-TAK $ITK in $DIR already has the $NAME lines" ;;
  *)  ok "infra-TAK $ITK in $DIR, running as $CUSER" ;;
esac
[ -f /opt/tak/CoreConfig.xml ] && [ -d /opt/tak/certs/files ] \
  || die "TAK Server isn't on this server (no /opt/tak/CoreConfig.xml). $PRODUCT has to run next to it. Nothing was changed."
ok "TAK Server is here"

OLD_MOD=no
for f in $FILES; do
  if [ -e "$DIR/$f" ] && ! cmp -s "$DIR/$f" "$WORK/$(basename "$f")"; then
    grep -qF "$REPO_LINE" "$DIR/modules/$KEY.py" 2>/dev/null \
      || die "$DIR/$f already exists and isn't from $PRODUCT. Nothing was changed."
    OLD_MOD=yes
  fi
done
[ "$OLD_MOD" = no ] || ok "Found an earlier copy of the module"

# TDBM from its own installer
OWN=no; OWN_DOMAIN=''; HERE=$(container_dir)
if [ -d "$OWN_DIR/data" ] || [ -f "$OWN_DIR/docker-compose.yml" ] || [ -f "$OWN_SITE" ]; then
  OWN=yes
  ok "Found $PRODUCT from its own installer in $OWN_DIR"
  OWN_DOMAIN=$(sed -n "s/^TDBM_DOMAIN=//p" "$OWN_DIR/$ENV_NAME" 2>/dev/null | tail -1 | tr -d "\"'" || true)
fi
case "$HERE" in ''|"$INSTALL_DIR"|"$OWN_DIR") ;; *) die "a container named $CONTAINER already runs here from $HERE. Nothing was changed." ;; esac
if [ -e "$INSTALL_DIR" ] && [ ! -e "$INSTALL_DIR/.git" ] && [ ! -d "$INSTALL_DIR/data" ]; then
  die "$INSTALL_DIR already exists and isn't $PRODUCT. Move it somewhere else, then run this file again. Nothing was changed."
fi
COPY=no; LINK=no
if [ "$OWN" = yes ] && [ -d "$OWN_DIR/data" ]; then
  [ -z "$(ls -A "$INSTALL_DIR/data" 2>/dev/null)" ] \
    || die "both $OWN_DIR/data and $INSTALL_DIR/data have $PRODUCT data in them, and this file won't choose between them. Move the one you don't want somewhere else, then run it again. Nothing was changed."
  COPY=yes
  # Finished backups are never written again, so where both folders are on one disk they take no second space.
  NEED=$(du -sk "$OWN_DIR/data" | cut -f1)
  if [ -d "$OWN_DIR/data/backups" ] && [ "$(stat -c %d "$OWN_DIR/data")" = "$(stat -c %d "$CHOME")" ]; then
    LINK=yes
    NEED=$((NEED - $(du -sk "$OWN_DIR/data/backups" | cut -f1)))
  fi
  FREE=$(df -Pk "$CHOME" | awk 'NR==2 {print $4}')
  [ "$FREE" -gt $((NEED + 1048576)) ] \
    || die "copying $PRODUCT's data needs $((NEED / 1024)) MB and 1 GB to spare, and $CHOME has $((FREE / 1024)) MB free. Nothing was changed."
fi

# The web address, worked out as infra-TAK does (tdbm_domain, else db.<domain>). An address of its own that
# the earlier install used goes on being used. Caddy can only get a certificate once the name points to this server.
FQDN=$(setting fqdn); FQDN=${FQDN%%:*}
[ -n "$FQDN" ] || die "infra-TAK has no domain set yet (Caddy's setup in the console). Nothing was changed."
CUSTOM=$(setting "${KEY}_domain")
SET_DOMAIN=''
if [ -z "$CUSTOM" ] && [ -n "$OWN_DOMAIN" ] && [ "$OWN_DOMAIN" != "$SUB.$FQDN" ] \
   && [[ "$OWN_DOMAIN" =~ ^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$ ]]; then
  SET_DOMAIN=$OWN_DOMAIN; CUSTOM=$OWN_DOMAIN
fi
case "$CUSTOM" in '') HOST="$SUB.$FQDN" ;; *.*) HOST="${CUSTOM%%:*}" ;; *) HOST="$CUSTOM.$FQDN" ;; esac
ips() { getent ahosts "$1" 2>/dev/null | awk '{print $1}' | sort -u | tr '\n' ' ' || true; }
HOST_IPS=$(ips "$HOST")
MY_IPS=" $(hostname -I 2>/dev/null || true) $(ips "$FQDN") "
DNS_OK=no
for ip in $HOST_IPS; do case "$MY_IPS" in *" $ip "*) DNS_OK=yes ;; esac; done
if [ "$DNS_OK" = yes ]; then
  ok "$HOST points to this server"
elif [ -z "$HOST_IPS" ]; then
  say "  ! $HOST has no DNS record yet. Add one pointing to this server before you press Deploy,"
  say "    or the page can't get its certificate. Everything else here works without it."
else
  say "  ! $HOST points to ${HOST_IPS% }, which isn't this server. Fix that DNS record before you press Deploy."
fi
OTHER_SITE=$(grep -lE "^[[:space:]]*(https?://)?${HOST//./\\.}(:[0-9]+)?[[:space:]]*(,|\{|$)" /etc/caddy/snippets.d/*.caddy 2>/dev/null | grep -vxF "$OWN_SITE" || true)
[ -z "$OTHER_SITE" ] || die "$(printf '%s ' $OTHER_SITE)already publishes $HOST in Caddy, and Caddy refuses two. Take that entry out, run: systemctl reload caddy, then run this file again. Nothing was changed."

# Authentik is the sign-in. Its access key is read the way infra-TAK reads it, and is never shown.
AK_RESULT=$(python3 - "$AK" "https://$HOST" "$CHOME/authentik/.env" /root/authentik/.env <<'PYEOF'
import json, sys, urllib.request
ak, host = sys.argv[1], sys.argv[2].lower()
keys = []
for path in sys.argv[3:]:
    try:
        lines = [l.strip() for l in open(path, encoding='utf-8', errors='replace').read().splitlines()]
    except OSError:
        continue
    for key in ('AUTHENTIK_TOKEN=', 'AUTHENTIK_BOOTSTRAP_TOKEN='):
        keys += [v for v in (l[len(key):].strip().strip('"\'') for l in lines if l.startswith(key)) if v]
if not keys:
    print('nokey'); sys.exit()
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
for key in keys:
    try:
        req = urllib.request.Request(ak + '/api/v3/providers/proxy/?page_size=500', headers={'Authorization': 'Bearer ' + key})
        found = json.load(opener.open(req, timeout=15))['results']
    except Exception:
        continue
    for p in found:
        if str(p.get('external_host') or '').rstrip('/').lower() == host and p.get('name') != 'TDBM Proxy':
            print('other', p.get('assigned_application_name') or p.get('name')); sys.exit()
    print('ok'); sys.exit()
print('refused')
PYEOF
) || AK_RESULT=refused
case "$AK_RESULT" in
  ok) ok "Authentik answers, and its access key works" ;;
  nokey) die "Authentik's access key wasn't found in $CHOME/authentik/.env or /root/authentik/.env. $NAME signs in through Authentik, so deploy Authentik in infra-TAK first. Nothing was changed." ;;
  other*) die "Authentik already has an application for https://$HOST (${AK_RESULT#other }), and two would get in each other's way. Delete that one in Authentik, then run this file again. Nothing was changed." ;;
  *) die "Authentik didn't accept its access key or didn't answer at $AK. Nothing was changed." ;;
esac

DEPLOYED=no
[ "$HERE" = "$INSTALL_DIR" ] && [ -n "$(setting "${KEY}_enabled")" ] && DEPLOYED=yes

# --- the plan --------------------------------------------------------------------------------------------
KEEP_DIR="$OWN_DIR.own-installer"
[ ! -e "$KEEP_DIR" ] || KEEP_DIR="$KEEP_DIR-$STAMP"
say ""
say "This is what it will do:"
n=1
step() { say "  $n. $1"; shift; for l in "$@"; do say "     $l"; done; n=$((n+1)); }
step "Keep a copy of everything it changes in $BACKUP"
step "Put the module's 3 files in $DIR (the module, its page and its logo)"
[ "$STATE" = in ] || step "Add its lines to $APP, so infra-TAK shows it in the Marketplace and" \
  "sidebar, publishes its page and signs people in to it"
step "Put a small script in $LIB that runs before each start of the" \
  "console. An infra-TAK update takes the module's lines out, and the script puts them back if they still" \
  "fit. If they don't, infra-TAK runs without the module until there is a newer $PRODUCT release."
[ -z "$SET_DOMAIN" ] || step "Set its address in infra-TAK's settings to $SET_DOMAIN, the one $PRODUCT uses now"
step "Restart the infra-TAK console (about a minute). TAK Server and everything else keep running."
if [ "$OWN" = yes ]; then
  step "Stop the $PRODUCT from its own installer, and take out its web address and its helper for" \
    "restarting TAK Server, because infra-TAK does both now. Its page is off until you press Deploy."
  [ "$COPY" = no ] || step "Copy its data (backups, history, audit log and settings) to $INSTALL_DIR/data"
  [ ! -d "$OWN_DIR" ] || step "Rename $OWN_DIR to $KEEP_DIR. Nothing in it is deleted."
fi
say ""
read -r -p "Type yes to go ahead, anything else to stop: " answer || answer=''
[ "$answer" = yes ] || die "you didn't type yes. Nothing was changed."
say ""

# --- the console -----------------------------------------------------------------------------------------
mkdir -p "$BACKUP"; chmod 700 "$BACKUPS" "$BACKUP"
cp -p "$APP" "$BACKUP/app.py"
cp -p "$SETTINGS" "$BACKUP/settings.json"
for f in $FILES; do [ ! -f "$DIR/$f" ] || cp -p "$DIR/$f" "$BACKUP/$(basename "$f")"; done
ok "Copies kept in $BACKUP"

set_domain() {  # set_domain <host, or nothing to take it out>. The console is stopped, so nothing else writes the file
  python3 - "$SETTINGS" "${KEY}_domain" "$1" <<'PYEOF'
import json, os, sys
path, key, value = sys.argv[1:]
with open(path, encoding='utf-8') as fh:
    s = json.load(fh)
if value:
    s[key] = value
else:
    s.pop(key, None)
st, tmp = os.stat(path), path + '.installer-tmp'
with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w', encoding='utf-8') as fh:
    json.dump(s, fh, indent=4)
os.chown(tmp, st.st_uid, st.st_gid)
os.chmod(tmp, st.st_mode & 0o777)
os.replace(tmp, path)
PYEOF
}

[ -d "$DIR/static/logos" ] || install -d -o "${OWNER%%:*}" -g "${OWNER##*:}" "$DIR/static/logos"
for f in $FILES; do install -m 644 -o "${OWNER%%:*}" -g "${OWNER##*:}" "$WORK/$(basename "$f")" "$DIR/$f"; done
ok "Put the module's files in $DIR"
if [ "$STATE" != in ]; then
  cat "$WORK/app.py" > "$APP"          # the same file, owner and mode: only what is in it changes
  ok "Added the $NAME lines to app.py"
fi
[ ! -d "$LIB" ] || cp -a "$LIB" "$BACKUP/lib"
keep_in
ok "The module will come back by itself after an infra-TAK update"
if [ -n "$SET_DOMAIN" ]; then
  systemctl stop takwerx-console || true
  set_domain "$SET_DOMAIN"; ok "Set its address to $SET_DOMAIN"
fi
if ! restart_console; then
  say "  The console didn't answer, so infra-TAK's code is being put back as it was."
  keep_out
  cat "$BACKUP/app.py" > "$APP"
  for f in $FILES; do
    aside "$DIR/$f" "$(basename "$f")"
    [ ! -f "$BACKUP/$(basename "$f")" ] || cp -p "$BACKUP/$(basename "$f")" "$DIR/$f"
  done
  if [ -d "$BACKUP/lib" ]; then cp -a "$BACKUP"/lib/. "$WORK/"; keep_in; fi
  if [ -n "$SET_DOMAIN" ]; then systemctl stop takwerx-console || true; set_domain ''; fi
  restart_console || true
  die "the console didn't start with $NAME, so infra-TAK's code is back as it was$([ "$OWN" = no ] || echo ", and your $PRODUCT wasn't touched"). See: journalctl -u takwerx-console -n 80"
fi

# --- the install from its own installer ------------------------------------------------------------------
if [ "$OWN" = yes ]; then
  OUT="$BACKUP/taken-out"; MADE=no
  put_back() {
    say "  $1. Putting your $PRODUCT back as it was."
    [ "$MADE" = no ] || mv "$INSTALL_DIR" "$INSTALL_DIR.unfinished-$STAMP" || true
    [ ! -f "$OUT/site" ] || cp -p "$OUT/site" "$OWN_SITE"
    [ ! -e "$OUT/helper" ] || cp -a "$OUT/helper" "$OWN_HELPER"
    for u in $OWN_UNITS; do [ ! -f "$OUT/$u" ] || cp -p "$OUT/$u" "/etc/systemd/system/$u"; done
    systemctl daemon-reload || true
    for u in $OWN_UNITS; do
      case "$u" in *.path) [ ! -f "$OUT/$u" ] || systemctl enable --now "$u" >/dev/null 2>&1 || true ;; esac
    done
    [ ! -f "$OWN_DIR/docker-compose.yml" ] || (cd "$OWN_DIR" && docker compose up -d) >/dev/null 2>&1 || true
    systemctl reload caddy || true
    die "$NAME is in infra-TAK's Marketplace, but your $PRODUCT couldn't be moved over, so it is back as it was. Run this file again to try again."
  }
  if [ "$HERE" = "$OWN_DIR" ]; then
    (cd "$OWN_DIR" && docker compose down) >/dev/null 2>&1 || put_back "It didn't stop"
    ok "Stopped the $PRODUCT from its own installer"
  fi
  for u in $OWN_UNITS; do
    [ -f "/etc/systemd/system/$u" ] || continue
    systemctl disable --now "$u" >/dev/null 2>&1 || true
    aside "/etc/systemd/system/$u" "$u"
  done
  [ ! -e "$OWN_HELPER" ] || aside "$OWN_HELPER" helper
  systemctl daemon-reload || true
  if [ -f "$OWN_SITE" ]; then
    aside "$OWN_SITE" site
    systemctl reload caddy || put_back "Caddy didn't reload without its site"
    ok "Took its web address out of Caddy (infra-TAK adds its own at Deploy)"
  fi
  if [ "$COPY" = yes ]; then
    [ -e "$INSTALL_DIR" ] || MADE=yes
    CGROUP=$(id -gn "$CUSER")
    install -d -m 700 -o "$CUSER" -g "$CGROUP" "$INSTALL_DIR"
    install -d -m 777 -o "$CUSER" -g "$CGROUP" "$INSTALL_DIR/data"
    while IFS= read -r -d '' p; do
      how=-a; [ "$LINK" = no ] || [ "$(basename "$p")" != backups ] || how=-al
      cp "$how" "$p" "$INSTALL_DIR/data/" || put_back "Its data couldn't be copied"
    done < <(find "$OWN_DIR/data" -mindepth 1 -maxdepth 1 -print0)
    ok "Copied its data to $INSTALL_DIR/data"
  fi
  if [ -d "$OWN_DIR" ]; then
    mv "$OWN_DIR" "$KEEP_DIR" || put_back "$OWN_DIR couldn't be renamed"
    ok "Renamed $OWN_DIR to $KEEP_DIR"
  fi
fi

say ""
if [ "$DEPLOYED" = yes ]; then
  say "Done. Reload the $NAME page in infra-TAK. Its Update button installs the newest release."
  exit 0
fi
say "Done. In infra-TAK, open Marketplace, then $NAME, and press Deploy."
say "Deploy builds it (a few minutes) and sets up https://$HOST in Caddy and Authentik."
say "Then open https://$HOST and sign in with your Authentik admin account."
[ "$OWN" = no ] || say "Once you have seen that your data is there, you can delete $KEEP_DIR yourself."
say "To take it out of infra-TAK again: press Remove on its page, then: sudo bash $0 --uninstall"
exit 0
__PAYLOAD_BELOW__
