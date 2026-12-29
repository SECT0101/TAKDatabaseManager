#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# TDBM (TAK Database Manager) 1.0.7 installer for a TAK Server (infra-TAK or plain TAK Server, with Docker).
#
#   sudo bash install-tdbm-1.0.7.sh              install or update
#   sudo bash install-tdbm-1.0.7.sh --uninstall  remove (keeps backups, history and settings)
#   sudo bash install-tdbm-1.0.7.sh --uninstall --purge   remove everything, backups too
#
# It looks at the server and picks for itself:
#   sign-in      Authentik (infra-TAK) when it is there, else TDBM's own admin accounts
#   web address  through Caddy when it is there, else TDBM's own HTTPS port
#   database     the one in TAK Server's CoreConfig.xml (native, container or another server)
#   users/groups Authentik tak_ groups when TAK Server uses LDAP, else TAK's UserAuthenticationFile.xml
# What it changes, and nothing else:
#   /opt/tdbm/                                 the app (Docker Compose), its settings, backups and logs
#   /etc/caddy/snippets.d/61-tdbm.caddy        the web address (only when Caddy is there)
#   Authentik: a "TDBM" application for the "authentik Admins" group (only with Authentik)
#   the database's data folder is mounted read-only into TDBM, only to measure that disk's free space
#   tdbm-takctl.path/.service + /usr/local/sbin/tdbm-takctl   only if you say yes: lets TDBM stop,
#                                              start and restart TAK Server (nothing else)
#   the firewall: opens TDBM's own port only if you say yes (only without Caddy)
# It does not change infra-TAK, TAK Server's settings, the database or any other Caddy site. The
# database is only changed from TDBM's page, by an admin, in Maintenance Mode.
set -euo pipefail

VERSION="1.0.7"
BUILD="dev"
APP_DIR=/opt/tdbm
SNIPPET=/etc/caddy/snippets.d/61-tdbm.caddy
CADDYFILE=/etc/caddy/Caddyfile
APP_PORT=8098
AK_UP=127.0.0.1:9090
AK_SLUG=tdbm
AK_NAME="TDBM"
AK_PROVIDER="TDBM Proxy"
CTL_BIN=/usr/local/sbin/tdbm-takctl
CTL_UNIT=/etc/systemd/system/tdbm-takctl

c_ok=$'\e[32m'; c_warn=$'\e[33m'; c_bad=$'\e[31m'; c_b=$'\e[1m'; c_0=$'\e[0m'
[ -t 1 ] || { c_ok=; c_warn=; c_bad=; c_b=; c_0=; }
ok()   { echo "  ${c_ok}OK${c_0}  $*"; }
warn() { echo "  ${c_warn}!!${c_0}  $*"; }
die()  { echo "  ${c_bad}ERROR${c_0} $*" >&2; exit 1; }
step() { echo; echo "${c_b}== $* ==${c_0}"; }

UNINSTALL=0; PURGE=0; ASSUME_YES=0
OPT_DOMAIN=""; OPT_PORT=""; OPT_CTL=""
while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall) UNINSTALL=1 ;;
    --purge) PURGE=1 ;;
    --yes|-y) ASSUME_YES=1 ;;
    --domain) OPT_DOMAIN="${2:-}"; shift ;;
    --port) OPT_PORT="${2:-}"; shift ;;
    --tak-control) OPT_CTL="${2:-}"; shift ;;
    -h|--help) sed -n '3,22p' "$0"; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
  shift
done

[ "$(id -u)" -eq 0 ] || die "run it with sudo"

ask() {  # ask "Question" "default" -> REPLY
  local q="$1" def="$2"
  if [ "$ASSUME_YES" -eq 1 ] || [ ! -t 0 ]; then REPLY="$def"; return; fi
  read -r -p "  $q [$def]: " REPLY || true
  REPLY="${REPLY:-$def}"
}

# ---------------------------------------------------------------- helpers

find_infratak_settings() {
  local f
  for f in /opt/infratak/.config/settings.json /opt/infra-TAK/.config/settings.json /root/infra-TAK/.config/settings.json \
           /home/*/infra-TAK/.config/settings.json /home/*/infratak/.config/settings.json; do
    [ -f "$f" ] && grep -q '"fqdn"' "$f" 2>/dev/null && { echo "$f"; return; }
  done
  find / -xdev -maxdepth 4 -ipath '*/infra*tak/.config/settings.json' -type f 2>/dev/null | head -1
}

json_get() {  # json_get file key
  python3 - "$1" "$2" <<'PY' 2>/dev/null || true
import json, sys
try:
    v = json.load(open(sys.argv[1])).get(sys.argv[2], '')
    print(v if isinstance(v, str) else '')
except Exception:
    pass
PY
}

env_get() {  # env_get file KEY
  [ -f "$1" ] || return 0
  sed -n "s/^$2=//p" "$1" | tail -1 | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}

find_authentik_env() {
  local f
  for f in /root/authentik/.env /home/*/authentik/.env; do
    [ -f "$f" ] && grep -q '^AUTHENTIK_BOOTSTRAP_TOKEN=' "$f" && { echo "$f"; return; }
  done
}

p12_opens() {  # p12_opens file password
  openssl pkcs12 -in "$1" -passin "pass:$2" -nokeys -noout >/dev/null 2>&1 && return 0
  openssl pkcs12 -legacy -in "$1" -passin "pass:$2" -nokeys -noout >/dev/null 2>&1
}

caddy_reload() {
  if caddy validate --config "$CADDYFILE" --adapter caddyfile >/tmp/tdbm-caddy-validate.log 2>&1; then
    systemctl reload caddy >>/tmp/tdbm-caddy-validate.log 2>&1 && return 0
  fi
  return 1
}

# Authentik API work, in Python (the host has it: infra-TAK is a Python app).
authentik() {  # authentik install|uninstall
  AK_TOKEN="$AK_TOKEN" AK_URL="http://$AK_UP" AK_SLUG="$AK_SLUG" AK_NAME="$AK_NAME" AK_PROVIDER="$AK_PROVIDER" \
  APP_URL="https://${DOMAIN:-}" COOKIE_DOMAIN="${COOKIE_DOMAIN:-}" python3 - "$1" <<'PY'
import json, os, sys, urllib.request, urllib.error
url, tok = os.environ['AK_URL'], os.environ['AK_TOKEN']
slug, name, pname = os.environ['AK_SLUG'], os.environ['AK_NAME'], os.environ['AK_PROVIDER']
H = {'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json', 'Accept': 'application/json'}

def call(method, path, body=None):
    req = urllib.request.Request(url + '/api/v3/' + path, method=method, headers=H,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise SystemExit('Authentik API %s %s: HTTP %d %s' % (method, path, e.code, e.read()[:300].decode('utf-8', 'replace')))

def results(path):
    return call('GET', path).get('results', [])

def outpost():
    ops = results('outposts/instances/?search=embedded')
    op = next((o for o in ops if 'embed' in (o.get('name') or '').lower()), None) or (ops[0] if ops else None)
    if not op:
        raise SystemExit('Authentik embedded outpost not found')
    return call('GET', 'outposts/instances/%s/' % op['pk'])

def pks(op):
    return [p if isinstance(p, int) else (p.get('pk') or p.get('id')) for p in op.get('providers') or []]

changed = False
if sys.argv[1] == 'install':
    flows = results('flows/instances/?designation=authorization')
    auth = next((f['pk'] for f in flows if 'implicit' in f.get('slug', '')), flows[0]['pk'] if flows else None)
    inv = results('flows/instances/?designation=invalidation')
    inval = next((f['pk'] for f in inv if 'provider' not in f.get('slug', '')), inv[0]['pk'] if inv else None)
    if not auth or not inval:
        raise SystemExit('Authentik authorization/invalidation flows not found')
    body = {'name': pname, 'authorization_flow': auth, 'invalidation_flow': inval, 'mode': 'forward_single',
            'external_host': os.environ['APP_URL'], 'access_token_validity': 'hours=12'}
    if os.environ.get('COOKIE_DOMAIN'):
        body['cookie_domain'] = os.environ['COOKIE_DOMAIN']
    prov = next((p for p in results('providers/proxy/?page_size=200') if p.get('name') == pname), None)
    if prov:
        call('PATCH', 'providers/proxy/%s/' % prov['pk'], body)
        ppk = prov['pk']
        print('  OK  Authentik provider updated')
    else:
        ppk = call('POST', 'providers/proxy/', body)['pk']
        print('  OK  Authentik provider created')
    app = next((a for a in results('core/applications/?page_size=200&superuser_full_list=true') if a.get('slug') == slug), None)
    abody = {'name': name, 'slug': slug, 'provider': ppk, 'meta_launch_url': os.environ['APP_URL'] + '/',
             'meta_description': 'TAK Database Manager', 'open_in_new_tab': True}
    if app:
        call('PATCH', 'core/applications/%s/' % slug, abody)
        print('  OK  Authentik application updated')
    else:
        app = call('POST', 'core/applications/', abody)
        print('  OK  Authentik application created')
    app = call('GET', 'core/applications/%s/' % slug)
    # only "authentik Admins" may open it (same as Node-RED on infra-TAK)
    grp = next((g for g in results('core/groups/?search=authentik+Admins') if g.get('name') == 'authentik Admins'), None)
    if not grp:
        raise SystemExit('Authentik group "authentik Admins" not found')
    binds = results('policies/bindings/?target=%s&page_size=200' % app['pk'])
    if not any(str(b.get('group')) == str(grp['pk']) for b in binds):
        call('POST', 'policies/bindings/', {'target': app['pk'], 'group': grp['pk'], 'order': 0, 'enabled': True,
                                            'negate': False, 'timeout': 30})
        print('  OK  Access limited to the "authentik Admins" group')
    else:
        print('  OK  Access already limited to "authentik Admins"')
    op = outpost()
    cur = pks(op)
    if ppk not in cur:
        call('PATCH', 'outposts/instances/%s/' % op['pk'], {'providers': cur + [ppk]})
        changed = True
        print('  OK  Added to the Authentik outpost')
else:
    prov = next((p for p in results('providers/proxy/?page_size=200') if p.get('name') == pname), None)
    op = outpost()
    if prov and prov['pk'] in pks(op):
        call('PATCH', 'outposts/instances/%s/' % op['pk'], {'providers': [p for p in pks(op) if p != prov['pk']]})
        changed = True
    if any(a.get('slug') == slug for a in results('core/applications/?page_size=200&superuser_full_list=true')):
        call('DELETE', 'core/applications/%s/' % slug)
        print('  OK  Authentik application removed')
    if prov:
        call('DELETE', 'providers/proxy/%s/' % prov['pk'])
        print('  OK  Authentik provider removed')
sys.exit(10 if changed else 0)
PY
}

restart_outpost() {  # restart_outpost "why"
  local c
  c=$(docker ps --format '{{.Names}}' | grep -E '^authentik[-_]server' | head -1 || true)
  if [ -n "$c" ]; then
    docker restart "$c" >/dev/null && ok "Authentik restarted to $1 (sign-in pauses for about a minute)"
  else
    warn "restart the Authentik server container yourself to $1"
  fi
}

remove_takctl() {
  if [ -f "$CTL_UNIT.path" ] || [ -f "$CTL_UNIT.service" ]; then
    systemctl disable --now tdbm-takctl.path >/dev/null 2>&1 || true
    rm -f "$CTL_UNIT.path" "$CTL_UNIT.service" "$CTL_BIN"
    systemctl daemon-reload
    ok "TAK control helper removed"
  fi
}

# ---------------------------------------------------------------- uninstall

if [ "$UNINSTALL" -eq 1 ]; then
  step "Removing TDBM"
  if [ -f "$APP_DIR/docker-compose.yml" ]; then
    (cd "$APP_DIR" && docker compose down --rmi all >/dev/null 2>&1) && ok "container stopped and removed"
  fi
  remove_takctl
  if [ -f "$SNIPPET" ]; then
    mv "$SNIPPET" "/tmp/61-tdbm.caddy.removed"
    if caddy_reload; then ok "web address removed from Caddy"; else warn "Caddy reload failed: see /tmp/tdbm-caddy-validate.log"; fi
  fi
  FW=$(env_get "$APP_DIR/tdbm.env" TDBM_FW)
  case "$FW" in
    ufw:*) ufw delete allow "${FW#ufw:}/tcp" >/dev/null 2>&1 && ok "closed port ${FW#ufw:} again (ufw)" ;;
    firewalld:*) firewall-cmd -q --permanent --remove-port="${FW#firewalld:}/tcp" && firewall-cmd -q --reload && ok "closed port ${FW#firewalld:} again (firewalld)" ;;
  esac
  AKENV=$(find_authentik_env || true)
  if [ -n "$AKENV" ] && [ "$(env_get "$APP_DIR/tdbm.env" TDBM_AUTH)" != "local" ]; then
    AK_TOKEN=$(env_get "$AKENV" AUTHENTIK_BOOTSTRAP_TOKEN)
    set +e; authentik uninstall; rc=$?; set -e
    [ $rc -eq 10 ] && restart_outpost "drop the removed site"
    [ $rc -ne 0 ] && [ $rc -ne 10 ] && warn "Authentik clean-up did not finish (remove the \"$AK_NAME\" application by hand)"
  fi
  if [ "$PURGE" -eq 1 ]; then
    rm -rf "$APP_DIR" && ok "removed $APP_DIR (backups, history, audit log and settings)"
  else
    find "$APP_DIR" -mindepth 1 -maxdepth 1 ! -name data ! -name tdbm.env ! -name .env ! -name tls -exec rm -rf {} + 2>/dev/null || true
    ok "kept $APP_DIR/data (backups, history, audit log); add --purge to remove it"
  fi
  echo "  The undo copies TDBM kept inside the TAK database (schema tdbm_undo) were left in place."
  echo "  To remove them: psql ... -c 'DROP SCHEMA tdbm_undo CASCADE' in the cot database."
  echo; echo "TDBM removed."
  exit 0
fi

# ---------------------------------------------------------------- checks

echo "${c_b}TDBM (TAK Database Manager) $VERSION installer, build $BUILD${c_0}"
step "Checking this server"
command -v docker >/dev/null || die "Docker is not installed"
docker compose version >/dev/null 2>&1 || die "the Docker Compose plugin is missing"
docker info >/dev/null 2>&1 || die "Docker is installed but not running (sudo systemctl start docker)"
ok "Docker $(docker version --format '{{.Server.Version}}' 2>/dev/null)"
command -v openssl >/dev/null || die "openssl not found"
command -v python3 >/dev/null || die "python3 not found"
[ -d /opt/tak ] || die "TAK Server not found in /opt/tak"
TAK_REAL=$(readlink -f /opt/tak)
[ -f "$TAK_REAL/CoreConfig.xml" ] || die "no CoreConfig.xml in $TAK_REAL"
ok "TAK Server in $TAK_REAL"
OLD_ENV="$APP_DIR/tdbm.env"

# the database TAK Server uses
read -r DB_HOST DB_PORT DB_NAME DB_USER <<<"$(python3 - "$TAK_REAL/CoreConfig.xml" <<'PY'
import re, sys, xml.etree.ElementTree as ET
try:
    root = ET.parse(sys.argv[1]).getroot()
except Exception:
    print('- - - -'); sys.exit()
for el in root.iter():
    if el.tag.rsplit('}', 1)[-1] == 'connection' and (el.get('url') or '').startswith('jdbc:postgresql:'):
        m = re.match(r'^jdbc:postgresql://([^/:?]+|\[[^\]]+\])(?::(\d+))?/([^?]+)', el.get('url'))
        if m:
            print(m.group(1).strip('[]'), m.group(2) or 5432, m.group(3), el.get('username') or 'martiuser')
            sys.exit()
print('- - - -')
PY
)"
[ "$DB_HOST" != "-" ] || die "CoreConfig.xml has no <connection url=\"jdbc:postgresql://...\"> (TDBM needs it to find the database)"
ok "TAK database: $DB_NAME on $DB_HOST:$DB_PORT (user $DB_USER, password from CoreConfig.xml)"

# how TDBM reaches it: host network (database here or on another server), or TAK's Docker network
# (container TAK Server: the database is a container that only that network can see)
NET_MODE=host; DOCKER_NET=""; API_HOST=127.0.0.1
LOCAL_NAMES=" 127.0.0.1 localhost ::1 $(hostname) $(hostname -f 2>/dev/null) $(hostname -I 2>/dev/null) "
if [[ "$LOCAL_NAMES" != *" $DB_HOST "* ]] && ! getent hosts "$DB_HOST" >/dev/null 2>&1; then
  # the Docker network on which a container is named or aliased like the database host
  DOCKER_NET=$(docker ps -q | xargs -r docker inspect 2>/dev/null | python3 -c '
import json, sys
want = sys.argv[1]
for c in json.load(sys.stdin):
    for net, cfg in ((c.get("NetworkSettings") or {}).get("Networks") or {}).items():
        names = set((cfg or {}).get("Aliases") or []) | set((cfg or {}).get("DNSNames") or []) | {c.get("Name", "").lstrip("/")}
        if want in names and net not in ("host", "bridge", "none"):
            print(net); sys.exit()
' "$DB_HOST" 2>/dev/null || true)
  if [ -n "$DOCKER_NET" ]; then NET_MODE=network
  else warn "$DB_HOST does not resolve here and is on no Docker network TDBM can find; TDBM tries the host network"; fi
fi
if [ "$NET_MODE" = network ]; then
  API_HOST=$(docker network inspect "$DOCKER_NET" --format '{{range .Containers}}{{.Name}} {{end}}' | tr ' ' '\n' | grep -x 'takserver' | head -1 || true)
  API_HOST=${API_HOST:-takserver}
  ok "container TAK Server: TDBM joins Docker network \"$DOCKER_NET\" (database $DB_HOST, admin API $API_HOST)"
elif [[ "$LOCAL_NAMES" == *" $DB_HOST "* ]]; then
  ok "the database runs on this server"
else
  ok "the database runs on another server ($DB_HOST): TDBM connects over the network"
fi

# where the database keeps its files: TDBM checks that disk's free space before restores, test restores and
# big undo copies (a full database disk stops PostgreSQL and TAK Server). Mounted read-only, only to measure it.
PGDATA_HOST=""
if [ "$NET_MODE" = network ]; then
  DBC=$(docker ps --format '{{.Names}}' | grep -x -e "$DB_HOST" -e takserver-db | head -1 || true)
  if [ -n "$DBC" ]; then
    DD=$(docker exec -u postgres "$DBC" psql -Atc 'show data_directory' 2>/dev/null || true)
    if [ -n "$DD" ]; then
      PGDATA_HOST=$(docker inspect -f '{{range .Mounts}}{{.Destination}}={{.Source}}{{"\n"}}{{end}}' "$DBC" | awk -F= -v dd="$DD" '
        index(dd, $1) == 1 && length($1) > best { best = length($1); src = $2 substr(dd, length($1) + 1) } END { print src }')
    fi
  fi
elif [[ "$LOCAL_NAMES" == *" $DB_HOST "* ]] && id postgres >/dev/null 2>&1; then
  PGDATA_HOST=$(cd / && runuser -u postgres -- psql -p "$DB_PORT" -Atc 'show data_directory' 2>/dev/null || true)
fi
if [ -n "$PGDATA_HOST" ] && [ -d "$PGDATA_HOST" ]; then
  ok "database files in $PGDATA_HOST: TDBM watches that disk's free space"
else
  PGDATA_HOST=""
  warn "TDBM cannot see the database server's disk: watch its free space yourself before big restores"
fi

HAVE_CADDY=0
if command -v caddy >/dev/null && [ -f "$CADDYFILE" ] && grep -qE '^\s*import\s+/etc/caddy/snippets\.d/\*\.caddy' "$CADDYFILE"; then
  HAVE_CADDY=1; ok "Caddy $(caddy version 2>/dev/null | awk '{print $1}') with snippets.d: the web address goes through Caddy"
elif command -v caddy >/dev/null && [ -f "$CADDYFILE" ]; then
  warn "Caddy is here but $CADDYFILE does not load /etc/caddy/snippets.d: TDBM serves HTTPS itself"
else
  ok "no Caddy: TDBM serves HTTPS itself"
fi

AUTH=local; AK_TOKEN=""
AKENV=$(find_authentik_env || true)
if [ -n "$AKENV" ]; then
  AK_TOKEN=$(env_get "$AKENV" AUTHENTIK_BOOTSTRAP_TOKEN)
  if curl -fsS -o /dev/null -H "Authorization: Bearer $AK_TOKEN" "http://$AK_UP/api/v3/core/users/me/" 2>/dev/null; then
    if [ "$HAVE_CADDY" -eq 1 ]; then AUTH=authentik; ok "Authentik: sign-in through Authentik (authentik Admins)"
    else warn "Authentik is here but Caddy is not: TDBM uses its own admin accounts"; fi
  else
    warn "Authentik found but its API on $AK_UP does not answer: TDBM uses its own admin accounts"
    AK_TOKEN=""
  fi
else
  ok "no Authentik: TDBM uses its own admin accounts"
fi

GRP_MODE=off
if grep -qiE '<auth[^>]*default="ldap"' "$TAK_REAL/CoreConfig.xml" && grep -qiE '<ldap[ >]' "$TAK_REAL/CoreConfig.xml"; then
  if [ -n "$AK_TOKEN" ]; then GRP_MODE=authentik; ok "users and groups: Authentik tak_ groups (TAK Server uses LDAP)"
  else warn "TAK Server uses LDAP but Authentik is not reachable: user and group changes stay off"; fi
elif [ -f "$TAK_REAL/UserAuthenticationFile.xml" ]; then
  GRP_MODE=file; ok "users and groups: TAK Server's UserAuthenticationFile.xml"
else
  warn "no UserAuthenticationFile.xml in $TAK_REAL: user and group changes stay off"
fi
UAF_MOUNT=0
[ "$GRP_MODE" != off ] && [ -f "$TAK_REAL/UserAuthenticationFile.xml" ] && UAF_MOUNT=1

if ss -ltnH "sport = :$APP_PORT" 2>/dev/null | grep -q . && ! docker ps --format '{{.Names}}' | grep -qx tdbm; then
  die "port $APP_PORT is already in use on this server"
fi

# ---------------------------------------------------------------- settings

step "Settings (press Enter to keep the value in brackets)"
SETTINGS=$(find_infratak_settings || true)
FQDN=""; CFG_PW=""
if [ -n "$SETTINGS" ]; then
  FQDN=$(json_get "$SETTINGS" fqdn)
  CFG_PW=$(json_get "$SETTINGS" tak_cert_password)
fi
[ -z "$FQDN" ] && FQDN=$(hostname -f 2>/dev/null || hostname)
D_DOMAIN=$(env_get "$OLD_ENV" TDBM_DOMAIN); D_DOMAIN=${D_DOMAIN:-db.$FQDN}
D_PORT=$(env_get "$OLD_ENV" TDBM_PUBLIC_PORT); D_PORT=${D_PORT:-8099}

DOMAIN=""; PUBLIC_PORT=""
if [ "$HAVE_CADDY" -eq 1 ]; then
  if [ -n "$OPT_DOMAIN" ]; then DOMAIN="$OPT_DOMAIN"; else ask "Web address for TDBM" "$D_DOMAIN"; DOMAIN="$REPLY"; fi
  [[ "$DOMAIN" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] && [[ "$DOMAIN" == *.* ]] || die "not a host name: $DOMAIN"
else
  if [ -n "$OPT_PORT" ]; then PUBLIC_PORT="$OPT_PORT"; else ask "HTTPS port for TDBM" "$D_PORT"; PUBLIC_PORT="$REPLY"; fi
  [[ "$PUBLIC_PORT" =~ ^[0-9]+$ ]] && [ "$PUBLIC_PORT" -ge 1 ] && [ "$PUBLIC_PORT" -le 65535 ] || die "not a port: $PUBLIC_PORT"
  if ss -ltnH "sport = :$PUBLIC_PORT" 2>/dev/null | grep -q . && ! docker ps --format '{{.Names}}' | grep -qx tdbm; then
    die "port $PUBLIC_PORT is already in use; run again with another port"
  fi
fi
COOKIE_DOMAIN=""
[ -n "$DOMAIN" ] && [ -n "$SETTINGS" ] && [ -n "$FQDN" ] && [[ "$DOMAIN" == *".$FQDN" ]] && COOKIE_DOMAIN=".$FQDN"

# TAK certificate password (for the admin API: groups re-read, Data Syncs): the one in use, TDCPC Web's,
# infra-TAK's setting, the TAK default, then ask. Checked against admin.p12.
ADMIN_P12="$TAK_REAL/certs/files/admin.p12"
TAK_PW=""
OLD_PW=$(env_get "$OLD_ENV" TDBM_TAK_CERT_PASSWORD)
TDCPC_PW=$(env_get /opt/tdcpc-web/tdcpc-web.env TDCPC_TAK_CERT_PASSWORD)
if [ -f "$ADMIN_P12" ]; then
  for pw in "$OLD_PW" "$TDCPC_PW" "$CFG_PW" atakatak; do
    [ -n "$pw" ] && p12_opens "$ADMIN_P12" "$pw" && { TAK_PW="$pw"; break; }
  done
  if [ -z "$TAK_PW" ] && [ -t 0 ] && [ "$ASSUME_YES" -eq 0 ]; then
    for _ in 1 2 3; do
      read -r -s -p "  TAK Server certificate password (opens admin.p12): " pw; echo
      p12_opens "$ADMIN_P12" "$pw" && { TAK_PW="$pw"; break; }
      warn "that password does not open admin.p12"
    done
  fi
  if [ -n "$TAK_PW" ]; then ok "TAK certificate password checked against admin.p12 (TDBM can use TAK Server's admin API)"
  else warn "no working certificate password: Data Syncs are deleted in the database, and TAK Server must be restarted to notice"; fi
else
  warn "no admin.p12 in $TAK_REAL/certs/files: TDBM cannot use TAK Server's admin API"
fi

# TAK control helper: TDBM may ask the host to stop / start / restart TAK Server (for restores and the Restart button)
TAK_KIND=""
if systemctl list-unit-files takserver.service >/dev/null 2>&1 && systemctl list-unit-files takserver.service | grep -q '^takserver.service'; then
  TAK_KIND=systemd
elif docker ps -a --format '{{.Names}}' | grep -qx takserver; then
  TAK_KIND=docker
fi
CTL=0
OLD_CTL=$(env_get "$OLD_ENV" TDBM_TAK_CONTROL)
if [ -n "$TAK_KIND" ]; then
  if [ -n "$OPT_CTL" ]; then REPLY="$OPT_CTL"
  else ask "Let TDBM stop/start TAK Server (restores, Restart button)? It can do nothing else. (y/n)" "$([ "$OLD_CTL" = 0 ] && echo n || echo y)"; fi
  [[ "$REPLY" =~ ^[Yy] ]] && CTL=1
else
  warn "no takserver.service and no takserver container: TDBM cannot stop or start TAK Server"
fi

if [ -n "$DOMAIN" ] && ! getent hosts "$DOMAIN" >/dev/null 2>&1; then
  warn "$DOMAIN does not resolve yet. Add a DNS record pointing it at this server;"
  warn "Caddy gets its certificate as soon as it resolves."
fi

NEW_ADMIN=""; NEW_PW=""
if [ "$AUTH" = local ] && [ ! -s "$APP_DIR/data/admins.json" ]; then
  [ -t 0 ] || die "run the installer in a terminal: it needs to create the first TDBM admin"
  echo "  TDBM needs a first admin account (more can be added later on its Settings tab)."
  while :; do
    read -r -p "  Admin user name: " NEW_ADMIN
    [[ "$NEW_ADMIN" =~ ^[A-Za-z0-9._@-]{2,64}$ ]] && break
    warn "2-64 letters, digits, dots, dashes, underscores or @"
  done
  while :; do
    read -r -s -p "  Password (10+ characters): " NEW_PW; echo
    read -r -s -p "  Same password again: " pw2; echo
    [ "${#NEW_PW}" -ge 10 ] && [ "$NEW_PW" = "$pw2" ] && break
    warn "the passwords differ or are shorter than 10 characters"
  done
fi

# ---------------------------------------------------------------- app

step "Installing the app"
install -d -m 755 "$APP_DIR"
install -d -m 700 "$APP_DIR/data" "$APP_DIR/data/ctl"
PAYLOAD_LINE=$(awk '/^__TDBM_PAYLOAD_BELOW__$/ {print NR + 1; exit 0}' "$0")
[ -n "$PAYLOAD_LINE" ] || die "this installer is damaged (no payload)"
TMPD=$(mktemp -d)
trap 'rm -rf "$TMPD"' EXIT
tail -n +"$PAYLOAD_LINE" "$0" | base64 -d | tar -xz -C "$TMPD"
rm -rf "$APP_DIR/tdbm"
cp -r "$TMPD"/. "$APP_DIR"/

if [ "$HAVE_CADDY" -eq 1 ]; then BIND="127.0.0.1:$APP_PORT"; TLS=""; BEHIND=1
else BIND="0.0.0.0:$PUBLIC_PORT"; TLS=1; BEHIND=0; fi
PUBLISH=""
if [ "$NET_MODE" = network ]; then          # own network namespace: listen on all its addresses, publish to the host
  if [ -n "$TLS" ]; then PUBLISH="0.0.0.0:$PUBLIC_PORT:$PUBLIC_PORT"; BIND="0.0.0.0:$PUBLIC_PORT"
  else PUBLISH="127.0.0.1:$APP_PORT:$APP_PORT"; BIND="0.0.0.0:$APP_PORT"; fi
fi

if [ -n "$TLS" ] && [ ! -s "$APP_DIR/tls/cert.pem" ]; then
  install -d -m 700 "$APP_DIR/tls"
  SAN="DNS:localhost,IP:127.0.0.1"
  for n in "$(hostname)" "$FQDN"; do
    [ -z "$n" ] && continue
    if [[ "$n" =~ ^[0-9.]+$ ]]; then SAN="$SAN,IP:$n"; else SAN="$SAN,DNS:$n"; fi
  done
  for ip in $(hostname -I 2>/dev/null); do [[ "$ip" == *:* ]] || SAN="$SAN,IP:$ip"; done
  SAN=$(echo "$SAN" | tr ',' '\n' | awk '!seen[$0]++' | paste -sd, -)
  openssl req -x509 -newkey rsa:3072 -nodes -days 1825 -subj "/CN=TDBM" -addext "subjectAltName=$SAN" \
    -keyout "$APP_DIR/tls/key.pem" -out "$APP_DIR/tls/cert.pem" >/dev/null 2>&1 || die "could not make the HTTPS certificate"
  chmod 600 "$APP_DIR/tls/key.pem"
  ok "HTTPS certificate made (self-signed; your browser asks you to accept it once)"
fi

FW=$(env_get "$OLD_ENV" TDBM_FW)
if [ -n "$TLS" ] && [ -z "$FW" ]; then
  if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q "Status: active"; then
    ask "Open port $PUBLIC_PORT/tcp in ufw? (y/n)" "n"
    if [[ "$REPLY" =~ ^[Yy] ]]; then ufw allow "$PUBLIC_PORT/tcp" >/dev/null && FW="ufw:$PUBLIC_PORT" && ok "ufw: port $PUBLIC_PORT open"; fi
  elif command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then
    ask "Open port $PUBLIC_PORT/tcp in firewalld? (y/n)" "n"
    if [[ "$REPLY" =~ ^[Yy] ]]; then firewall-cmd -q --permanent --add-port="$PUBLIC_PORT/tcp" && firewall-cmd -q --reload && FW="firewalld:$PUBLIC_PORT" && ok "firewalld: port $PUBLIC_PORT open"; fi
  fi
fi

RET_DIR=""
for d in "$TAK_REAL/conf/retention" "$TAK_REAL/retention"; do [ -d "$d" ] && { RET_DIR="$d"; break; }; done

PROXY_KEY=$(env_get "$OLD_ENV" TDBM_PROXY_KEY)
[ "$AUTH" = authentik ] && [ -z "$PROXY_KEY" ] && PROXY_KEY=$(openssl rand -hex 24)
[ "$AUTH" = authentik ] || PROXY_KEY=""
umask 077
cat > "$APP_DIR/tdbm.env" <<EOF
# TDBM settings (written by the installer). Keep this file private: it holds passwords.
# The database password is not here: TDBM reads it from TAK Server's CoreConfig.xml.
TDBM_BIND=$BIND
TDBM_TLS=$TLS
TDBM_BEHIND_PROXY=$BEHIND
TDBM_PUBLIC_PORT=$PUBLIC_PORT
TDBM_DOMAIN=$DOMAIN
TDBM_AUTH=$AUTH
TDBM_GROUPS=$GRP_MODE
TDBM_AK_URL=$([ "$GRP_MODE" = authentik ] && echo "http://$( [ "$NET_MODE" = network ] && echo host.docker.internal:9090 || echo "$AK_UP")")
TDBM_AK_TOKEN=$([ "$GRP_MODE" = authentik ] && echo "$AK_TOKEN")
TDBM_FW=$FW
TDBM_TAK_API_HOST=$API_HOST
TDBM_TAK_CERT_PASSWORD=$TAK_PW
TDBM_TAK_CONTROL=$CTL
TDBM_PROXY_KEY=$PROXY_KEY
EOF
printf 'TAK_REAL=%s\n' "$TAK_REAL" > "$APP_DIR/.env"
{
  echo "# written by the installer for this server"
  echo "services:"
  echo "  tdbm:"
  if [ "$NET_MODE" = host ]; then
    echo "    network_mode: host   # reaches the database and TAK Server's admin port on this host; listens on $BIND only"
  else
    echo "    networks: [takserver_net]"
    echo "    ports: [\"$PUBLISH\"]"
    echo "    extra_hosts: [\"host.docker.internal:host-gateway\"]"
  fi
  echo "    volumes:"
  echo "      - ./data:/data"
  [ -n "$TLS" ] && echo "      - ./tls:/tls:ro"
  [ "$UAF_MOUNT" = 1 ] && echo "      - \${TAK_REAL:-/opt/tak}/UserAuthenticationFile.xml:/tak/UserAuthenticationFile.xml   # group changes"
  [ -n "$RET_DIR" ] && echo "      - $RET_DIR:/tak/retention:ro"
  [ -f "$TAK_REAL/version.txt" ] && echo "      - \${TAK_REAL:-/opt/tak}/version.txt:/tak/version.txt:ro"
  [ -n "$PGDATA_HOST" ] && echo "      - $PGDATA_HOST:/pgdata:ro   # only to measure the database disk's free space"
  [ "$UAF_MOUNT" = 1 ] && echo "    cap_add: [DAC_READ_SEARCH, DAC_OVERRIDE]   # write TAK Server's user file (keeps its owner)"
  if [ "$NET_MODE" = network ]; then
    echo "networks:"
    echo "  takserver_net:"
    echo "    name: $DOCKER_NET"
    echo "    external: true"
  fi
} > "$APP_DIR/docker-compose.override.yml"
umask 022
chmod 600 "$APP_DIR/tdbm.env" "$APP_DIR/.env"
ok "files in $APP_DIR"

if [ "$CTL" = 1 ]; then
  cat > "$CTL_BIN" <<EOF
#!/bin/sh
# tdbm-takctl: runs when TDBM asks (file $APP_DIR/data/ctl/request = "<stop|start|restart|status> <id>").
# Allowed: stopping, starting and restarting TAK Server; nothing else. Written by install-tdbm.sh.
# The container can write in this folder, so nothing in it is trusted: no links are followed, the
# request is read only after checking it is a small plain file, and the answer goes to a new file.
umask 077
# The folder itself could be swapped for a link too, so it is entered first, and only used if it is the real one.
cd -P $APP_DIR/data/ctl 2>/dev/null || exit 0
[ "\$(/bin/pwd -P)" = "\$(realpath $APP_DIR/data)/ctl" ] || exit 0
REQ=./request
[ -e "\$REQ" ] || [ -L "\$REQ" ] || exit 0
if [ -L "\$REQ" ] || [ ! -f "\$REQ" ] || [ "\$(stat -c %s "\$REQ")" -gt 200 ]; then rm -f "\$REQ"; exit 0; fi
LINE=\$(head -c 200 "\$REQ" | head -n 1)
rm -f "\$REQ"
ACTION=\${LINE%% *}; ID=\${LINE#* }
case "\$ACTION" in stop|start|restart|status) ;; *) exit 0 ;; esac
case "\$ID" in *[!0-9a-f]*|'') exit 0 ;; esac
[ "\${#ID}" -eq 32 ] || exit 0
if [ "$TAK_KIND" = systemd ]; then
  if [ "\$ACTION" = status ]; then OUT=\$(systemctl is-active takserver 2>&1); RC=0
  else OUT=\$(timeout 300 systemctl "\$ACTION" takserver 2>&1); RC=\$?; fi
else
  if [ "\$ACTION" = status ]; then OUT=\$(docker inspect -f '{{.State.Status}}' takserver 2>&1); RC=0
  else OUT=\$(timeout 300 docker "\$ACTION" takserver 2>&1); RC=\$?; fi
fi
logger -t tdbm-takctl "TDBM asked: \$ACTION takserver (exit \$RC)"
TMP=\$(mktemp -u ./.result.XXXXXX) || exit 1
set -C      # the file must be new: a link put there first is not written through
printf '%s %s\n%s\n' "\$ID" "\$RC" "\$(printf '%s' "\$OUT" | head -c 2000)" > "\$TMP" || exit 1
rm -f ./result
mv -fT "\$TMP" ./result
EOF
  chmod 750 "$CTL_BIN"
  cat > "$CTL_UNIT.service" <<EOF
[Unit]
Description=TDBM: stop/start TAK Server when TDBM asks
[Service]
Type=oneshot
ExecStart=$CTL_BIN
EOF
  cat > "$CTL_UNIT.path" <<EOF
[Unit]
Description=TDBM: watch for stop/start requests for TAK Server
[Path]
PathChanged=$APP_DIR/data/ctl/request
[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable --now tdbm-takctl.path >/dev/null 2>&1 || die "could not start tdbm-takctl.path"
  ok "TAK control helper on ($TAK_KIND): TDBM can stop/start/restart TAK Server"
else
  remove_takctl
fi

echo "  ..  building the image (first time takes a few minutes)"
(cd "$APP_DIR" && docker compose build --pull -q) || die "image build failed"
docker rm -f tdbm >/dev/null 2>&1 || true      # the old container goes, so the old build can never keep answering
(cd "$APP_DIR" && docker compose up -d --force-recreate) >/dev/null 2>&1 || die "container did not start: docker logs tdbm"
if [ -n "$TLS" ]; then HC="https://127.0.0.1:$PUBLIC_PORT/healthz"; else HC="http://127.0.0.1:$APP_PORT/healthz"; fi
for _ in $(seq 1 30); do
  curl -fsSk "$HC" >/dev/null 2>&1 && break
  sleep 2
done
curl -fsSk "$HC" >/dev/null 2>&1 || die "the app does not answer: docker logs tdbm"
RUNNING=$(curl -fsSk "$HC" 2>/dev/null | sed -n 's/^ok //p')
[ "$RUNNING" = "$BUILD" ] || die "the running TDBM is build '${RUNNING:-unknown}', not this installer's build $BUILD: the new image did not replace it (docker logs tdbm; docker compose -f $APP_DIR/docker-compose.yml ps)"
ok "TDBM $VERSION build $BUILD running ($AUTH sign-in)"

DBCHK=$(docker exec tdbm python -c '
from tdbm.db import Database
i = Database("/tak/CoreConfig.xml").info(fresh=True)
print("OK PostgreSQL %s, %.0f MB, user may %s" % (i["version"].split()[0], i["size"] / 1048576, "restore (create/rename databases)" if (i.get("superuser") or i.get("createdb")) else "NOT create databases (restore off)") if i["ok"] else "FAIL " + i.get("error", ""))' 2>&1 || true)
case "$DBCHK" in
  OK*) ok "database reached: ${DBCHK#OK }" ;;
  *) warn "TDBM cannot reach the database yet: ${DBCHK#FAIL }"; warn "open TDBM's Fix-It tab for what to do" ;;
esac

if [ "$GRP_MODE" = authentik ]; then
  if docker exec tdbm python -c 'import os, urllib.request
r = urllib.request.Request(os.environ["TDBM_AK_URL"] + "/api/v3/core/users/me/", headers={"Authorization": "Bearer " + os.environ["TDBM_AK_TOKEN"]})
urllib.request.urlopen(r, timeout=8)' >/dev/null 2>&1; then ok "Authentik API reached (users and groups)"
  else warn "TDBM cannot reach Authentik's API from its container: the Users & Groups tab shows devices only"; fi
fi

if [ -n "$NEW_ADMIN" ]; then
  printf '%s\n%s\n' "$NEW_ADMIN" "$NEW_PW" | docker exec -i tdbm python -c '
import sys
from tdbm.auth import Admins
name, pw = sys.stdin.read().split("\n")[:2]
Admins("/data").add(name, pw)' || die "could not create the admin account"
  NEW_PW=""
  ok "admin account $NEW_ADMIN created"
fi

# ---------------------------------------------------------------- Authentik

if [ "$AUTH" = authentik ]; then
  step "Authentik sign-in"
  set +e; authentik install; rc=$?; set -e
  [ $rc -eq 0 ] || [ $rc -eq 10 ] || die "Authentik setup failed"
fi

# ---------------------------------------------------------------- Caddy

if [ "$HAVE_CADDY" -eq 1 ]; then
  step "Caddy"
  install -d -m 755 /etc/caddy/snippets.d
  BACKUP=""
  [ -f "$SNIPPET" ] && { BACKUP="$TMPD/snippet.bak"; cp "$SNIPPET" "$BACKUP"; }
  if [ "$AUTH" = authentik ]; then
    SIGNIN="        # never trust sign-in headers sent by a browser
        request_header -X-Authentik-Username
        request_header -X-Authentik-Groups
        request_header -X-Authentik-Email
        request_header -X-Authentik-Name
        request_header -X-Authentik-Uid
        request_header -X-Authentik-Jwt
        request_header -X-Authentik-Meta-App
        reverse_proxy /outpost.goauthentik.io/* $AK_UP
        forward_auth $AK_UP {
            uri /outpost.goauthentik.io/auth/caddy
            copy_headers X-Authentik-Username X-Authentik-Meta-App
            header_up X-Forwarded-Host {http.request.hostport}
            header_up X-Forwarded-Proto {http.request.scheme}
        }
        # the sign-in must be for this application, not another one on the same outpost
        @ak_other_app not header X-Authentik-Meta-App $AK_SLUG
        respond @ak_other_app \"Sign-in was checked for another application.\" 403
        request_header -X-Authentik-Meta-App
        # proves to TDBM that the request came through Caddy and Authentik
        request_header X-TDBM-Proxy-Key $PROXY_KEY"
    HOW="Sign-in through Authentik (application \"$AK_SLUG\", group \"authentik Admins\")."
  else
    SIGNIN="        # sign-in is TDBM's own; it ignores these headers, and they are removed anyway
        request_header -X-Authentik-Username
        request_header -X-TDBM-Proxy-Key"
    HOW="Sign-in with TDBM's own admin accounts."
  fi
  umask 077
  cat > "$SNIPPET" <<EOF
# TDBM $VERSION (written by install-tdbm.sh; re-run it to change, --uninstall to remove)
# $HOW
$DOMAIN {
    route {
$SIGNIN
        reverse_proxy 127.0.0.1:$APP_PORT {
            transport http {
                read_timeout 2h
                write_timeout 2h
            }
        }
    }
    request_body {
        max_size 50GB
    }
    header {
        Strict-Transport-Security "max-age=31536000"
        -Server
    }
}
EOF
  umask 022
  # the snippet holds the proxy key: readable by Caddy's group only, when Caddy runs as its own user
  if getent group caddy >/dev/null 2>&1; then chown root:caddy "$SNIPPET" && chmod 640 "$SNIPPET"; else chmod 644 "$SNIPPET"; fi
  if caddy_reload; then
    ok "https://$DOMAIN added to Caddy"
  else
    if [ -n "$BACKUP" ]; then cp "$BACKUP" "$SNIPPET"; else rm -f "$SNIPPET"; fi
    caddy_reload || true
    cat /tmp/tdbm-caddy-validate.log >&2 || true
    die "Caddy did not accept the new site; nothing was changed in Caddy"
  fi
  [ "$AUTH" = authentik ] && [ $rc -eq 10 ] && restart_outpost "load the new site"
fi

echo
echo "${c_ok}${c_b}TDBM $VERSION is installed.${c_0}"
if [ -n "$DOMAIN" ]; then
  echo "  Open https://$DOMAIN and sign in $([ "$AUTH" = authentik ] && echo "with an Authentik admin account" || echo "with your TDBM admin account")."
else
  echo "  Open https://<this server's name or IP>:$PUBLIC_PORT and sign in with your TDBM admin account."
  [ -z "$FW" ] && echo "  If a firewall is in front of this server, allow TCP port $PUBLIC_PORT there."
fi
echo "  First step on the page: Backups > Back up now, and turn on scheduled backups."
echo "  App files, backups and logs: $APP_DIR    Logs: docker logs tdbm"
echo "  Update: run a newer installer.  Remove: sudo bash $(basename "$0") --uninstall"
exit 0
