# SPDX-License-Identifier: AGPL-3.0-or-later
"""TAK Database Manager (TDBM) as an infra-TAK Marketplace module.

Backs up, restores, cleans up and fixes TAK Server's database.

The application is a Docker container built from its own git repository. This module fetches that repository at a
pinned release (tag and commit), sets it up for this server, starts it, and publishes it at db.<fqdn> behind
Authentik. Authentik is the only sign-in: Caddy adds a secret after Authentik let the visitor through, and the app
answers nobody without it. Update asks GitHub for the newest published release and installs it, as infra-TAK's
Remote Assist does; an admin can also install an update file by hand (Manual Update).

Upstream: https://github.com/SECT0101/TAKDatabaseManager (GNU AGPL-3.0-or-later).

Nothing is opened in the firewall. The app listens on 127.0.0.1:8098 only, and Caddy reaches it there.
"""
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import tarfile
import threading
import time

KEY = 'tdbm'
NAME = 'TAK Database Manager'
PRODUCT = 'TDBM'       # what the app calls itself
GH_REPO = 'SECT0101/TAKDatabaseManager'      # where Update and Check look for the newest release
REPO = f'https://github.com/{GH_REPO}.git'
TAG = 'v1.0.7'
SHA = 'f383655bbfa666ab533bb6e46659b0d43ca11ed5'  # the commit TAG points to
CHANNEL = 'release'           # the only update channel for now: GitHub's newest published release (not a pre-release)
RELEASE_TAG_RE = re.compile(r'^v(\d+\.\d+\.\d+)$')
VERSION_RE = re.compile(r'''(?m)^__version__\s*=\s*["'](\d+\.\d+\.\d+)["']\s*$''')
CHECK_TTL = 1800              # a check is remembered for 30 minutes, as infra-TAK's own release checks are
PACKAGE = 'tdbm'             # the app's Python package in its repository
PROJECT = 'tdbm'         # fixed by "name:" in the upstream docker-compose.yml, with the service and container
INSTALL_DIR = os.path.expanduser(f'~/{PROJECT}')
DATA_DIR = os.path.join(INSTALL_DIR, 'data')             # mounted at /data in the container
ENV_FILE = os.path.join(INSTALL_DIR, f'{PROJECT}.env')
BUILT_FILE = os.path.join(INSTALL_DIR, '.built-commit')   # the commit the running container was built from
UPLOADED_FILE = os.path.join(INSTALL_DIR, '.uploaded')   # which uploaded update file the code came from, if any
ICON = '/static/logos/tdbm-logo.png'
MAX_UPLOAD = 50 * 1024 * 1024         # an update file is about 2 MB
MAX_UNPACKED = 200 * 1024 * 1024
MAX_FILES = 5000
PORT = 8098
STANDALONE_DIR = '/opt/tdbm'                             # the edition with its own installer, if it is here too
STANDALONE_SITE = '/etc/caddy/snippets.d/61-tdbm.caddy'
AUTHENTIK_SLUG, AUTHENTIK_PROVIDER = 'tdbm', 'TDBM Proxy'
TAK_DIR = '/opt/tak'
S_ENABLED, S_COMMIT, S_DOMAIN = 'tdbm_enabled', 'tdbm_commit_sha', 'tdbm_domain'
S_PROXY_SECRET = 'tdbm_proxy_secret'   # what Caddy adds after Authentik's sign-in (64 hex characters)
S_TAK_CONTROL = 'tdbm_tak_control'         # may TDBM stop and start TAK Server (the box on the Deploy card)
SETTINGS_KEYS = [S_ENABLED, S_COMMIT, S_DOMAIN, S_PROXY_SECRET, S_TAK_CONTROL]

_update = {'running': False, 'complete': False, 'error': False, 'log': [], 'finished': None}
_update_lock = threading.Lock()
_release = {'ts': 0, 'release': None, 'why': ''}     # the last check of GitHub
_release_lock = threading.Lock()
_GIT_ENV = dict(os.environ, GIT_TERMINAL_PROMPT='0')  # never wait for a user name GitHub would ask for


def _plog(msg):
    try:
        from . import job_log
        job_log(KEY, msg)
    except Exception:  # noqa: BLE001 - logging must never stop a deploy
        print(f'[{KEY}] {msg}', flush=True)


# --- helpers ----------------------------------------------------------------------------------------

def _git(*args, timeout=120):
    r = subprocess.run(['git', '-C', INSTALL_DIR, *args], capture_output=True, text=True, timeout=timeout,
                       env=_GIT_ENV)
    if r.returncode != 0:
        raise RuntimeError(f'git {args[0]} failed: {(r.stderr or r.stdout).strip()[:300]}')
    return r.stdout.strip()


def _head():
    try:
        return _git('rev-parse', 'HEAD', timeout=15)
    except Exception:  # noqa: BLE001
        return ''


def _built():
    """The commit the containers were last built from by a deploy or update that finished, or '' if none was
    recorded. HEAD moves before the build, so a build that failed leaves HEAD at the release over older containers."""
    try:
        with open(BUILT_FILE, encoding='utf-8') as fh:
            return fh.read().strip()
    except OSError:
        return ''


def _note_built(sha):
    try:
        tmp = BUILT_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            fh.write(sha + '\n')
        os.replace(tmp, BUILT_FILE)
    except OSError as e:          # only the page's "didn't finish" note depends on it
        _plog(f'Could not note the built commit in {BUILT_FILE}: {e}')


def _init_repo():
    """INSTALL_DIR as an empty git copy of REPO. Not `git clone`: the data folder may be there already (a new Deploy
    after a Remove, or data an installer moved here), and clone wants an empty folder."""
    os.makedirs(INSTALL_DIR, mode=0o700, exist_ok=True)
    if not os.path.isdir(os.path.join(INSTALL_DIR, '.git')):
        _git('init', '-q')
        _git('remote', 'add', 'origin', REPO)
    _git('remote', 'set-url', 'origin', REPO)


def _checkout_pin():
    """The pinned commit, and nothing else: anything else in the folder is put back as it was released."""
    _init_repo()
    if _head() != SHA:
        _git('fetch', '-q', '--depth=1', 'origin', SHA, timeout=300)
    _git('checkout', '-q', '--force', SHA)
    _git('clean', '-q', '-f', '-d', '-e', '.built-commit')     # the data folder and settings files are ignored by git
    if os.path.lexists(UPLOADED_FILE):
        os.remove(UPLOADED_FILE)
    if _head() != SHA:
        raise RuntimeError(f'the release commit is not {SHA[:7]}; refusing to run it')


# --- the newest release on GitHub ------------------------------------------------------------------------
# As infra-TAK's Remote Assist does (_remote_assist_latest_release and _remote_assist_checkout_release): the tag comes
# from github.com's /releases/latest redirect (then the API), it must be a plain vX.Y.Z, and the tag's own code must
# say the same version. The answer is remembered for CHECK_TTL; Check and Update ask again.

def _say(msg):
    """The console's own log (journalctl), as infra-TAK's release checks print: not the Deploy log."""
    print(f'[{KEY}] {msg}', flush=True)


def _version_tuple(v):
    m = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)', (v or '').strip())
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def _code_version():
    """The version the code in INSTALL_DIR says it is (PACKAGE/__init__.py), or ''."""
    try:
        with open(os.path.join(INSTALL_DIR, PACKAGE, '__init__.py'), encoding='utf-8', errors='replace') as fh:
            m = VERSION_RE.search(fh.read(65536))
        return m.group(1) if m else ''
    except OSError:
        return ''


def _http_get(url, method='GET', timeout=8):
    """(final address after redirects, up to 64 KB of the body)."""
    import urllib.request
    req = urllib.request.Request(url, method=method, headers={'User-Agent': 'infra-TAK',
                                                              'Accept': 'application/vnd.github+json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return str(r.geturl() or ''), (r.read(65536) if method != 'HEAD' else b'')


def _latest_tag():
    """The tag of the newest published release (pre-releases are not), or '' when GitHub has none to show."""
    import urllib.error
    import urllib.parse
    base = f'https://github.com/{GH_REPO}/releases/'
    try:
        final, _ = _http_get(base + 'latest', method='HEAD')
        if final.lower().startswith((base + 'tag/').lower()):
            return urllib.parse.unquote(final[len(base) + 4:].split('?', 1)[0].split('#', 1)[0])
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    try:
        _, body = _http_get(f'https://api.github.com/repos/{GH_REPO}/releases/latest')
        return str((json.loads(body.decode('utf-8', 'replace')) or {}).get('tag_name') or '').strip()
    except urllib.error.HTTPError as e:
        if e.code == 404:           # no published release, or the repository is private
            return ''
        raise


def _tag_commit(tag):
    """The commit a tag points to, from git itself, or ''."""
    r = subprocess.run(['git', 'ls-remote', REPO, f'refs/tags/{tag}', f'refs/tags/{tag}^{{}}'],
                       capture_output=True, text=True, timeout=30, env=_GIT_ENV)
    refs = dict(reversed(line.split('\t', 1)) for line in r.stdout.splitlines() if '\t' in line)
    commit = refs.get(f'refs/tags/{tag}^{{}}') or refs.get(f'refs/tags/{tag}') or ''
    return commit if r.returncode == 0 and re.fullmatch(r'[0-9a-f]{40}', commit) else ''


def _latest_release(fresh=False):
    """The newest published release as {'tag', 'version', 'commit'}, or None (then _release['why'] says why:
    'no-release', 'unreachable' or 'bad-release'). Never raises."""
    now = time.time()
    with _release_lock:
        if not fresh and _release['ts'] and now - _release['ts'] < CHECK_TTL:
            return _release['release']
    release, why = None, 'unreachable'
    try:
        tag = _latest_tag()
        if not tag:
            why = 'no-release'
        elif not RELEASE_TAG_RE.fullmatch(tag):
            why = 'bad-release'
            _say(f'The newest release on GitHub is named {tag[:40]!r}, not vX.Y.Z, so it was not used')
        else:
            want = RELEASE_TAG_RE.fullmatch(tag).group(1)
            _, body = _http_get(f'https://raw.githubusercontent.com/{GH_REPO}/refs/tags/{tag}/{PACKAGE}/__init__.py')
            m = VERSION_RE.search(body.decode('utf-8', 'replace'))
            commit = _tag_commit(tag)
            if not m or m.group(1) != want:
                why = 'bad-release'
                _say(f'Release {tag} says it is version {m.group(1) if m else "?"}, so it was not used')
            elif commit:
                release, why = {'tag': tag, 'version': want, 'commit': commit}, ''
    except Exception as e:  # noqa: BLE001 - a check that fails says so on the page; it never stops anything
        _say(f'Could not check GitHub for a newer release: {str(e)[:200]}')
    with _release_lock:
        _release.update({'ts': now, 'release': release, 'why': why})
    return release


def _why_no_release():
    return {'no-release': f'GitHub has no published {PRODUCT} release to show this server',
            'bad-release': f"the newest {PRODUCT} release on GitHub doesn't check out (its name and its version "
                           "disagree)",
            }.get(_release['why'], "this server couldn't reach GitHub")


def _checkout_release(rel):
    """The release's commit, and nothing else, as _checkout_pin does for the pinned one."""
    tag, commit = rel['tag'], rel['commit']
    _init_repo()
    if _head() != commit:
        _git('fetch', '-q', '--depth=1', 'origin', f'+refs/tags/{tag}:refs/tags/{tag}', timeout=300)
        got = _git('rev-parse', '--verify', '-q', f'refs/tags/{tag}^{{commit}}', timeout=15)
        if got != commit:
            raise RuntimeError(f'{tag} fetched as commit {got[:7] or "?"}, but GitHub said {commit[:7]}')
    _git('checkout', '-q', '--force', commit)
    _git('clean', '-q', '-f', '-d', '-e', '.built-commit')     # the data folder and settings files are ignored by git
    if os.path.lexists(UPLOADED_FILE):
        os.remove(UPLOADED_FILE)
    if _head() != commit:
        raise RuntimeError(f'the code is not at {tag} ({commit[:7]}); refusing to run it')
    if _code_version() != rel['version']:
        raise RuntimeError(f'{tag} says it is version {_code_version() or "?"}; refusing to run it')


# --- Docker ---------------------------------------------------------------------------------------------

def _compose_argv(*args):
    return ['docker', 'compose', '--project-directory', INSTALL_DIR, *args]


def _ok(result):
    """_broker_compose's answer, read leniently: a bool, a return code, (rc, output), or a CompletedProcess."""
    if isinstance(result, bool):
        return result
    if isinstance(result, int):
        return result == 0
    if isinstance(result, tuple) and result:
        return _ok(result[0])
    rc = getattr(result, 'returncode', None)
    return rc == 0 if rc is not None else bool(result)


def _output(result):
    """The end of what a compose command printed, when _broker_compose hands it back."""
    if isinstance(result, tuple) and len(result) > 1:
        out = result[1]
    else:
        out = (getattr(result, 'stdout', '') or '') + (getattr(result, 'stderr', '') or '')
    if isinstance(out, bytes):
        out = out.decode('utf-8', 'replace')
    return out.strip()[-1500:] if isinstance(out, str) else ''


def _compose(ctx, action, timeout, say=None):
    result = ctx['_broker_compose'](INSTALL_DIR, action, timeout=timeout)
    ok = _ok(result)
    if say and not ok:
        for line in _output(result).splitlines()[-15:]:
            say(f'  {line}')
    return ok


def _state(ctx, fmt):
    """What `docker inspect` says about the container, or ''."""
    # text=True as infra-TAK's own modules ask: without it probe_run hands back bytes, and b'true' != 'true'.
    try:
        r = ctx['probe_run'](['docker', 'inspect', '--format', fmt, PROJECT], capture_output=True, text=True, timeout=8)
        return (getattr(r, 'stdout', '') or '').strip() if getattr(r, 'returncode', 1) == 0 else ''
    except Exception:  # noqa: BLE001
        return ''


# --- this server --------------------------------------------------------------------------------------

def _test(ctx, flag, path):
    """`test -f path` and friends, as root: the console's own user can't look into TAK Server's folders."""
    try:
        return subprocess.run(ctx['_sudo_wrap'](['test', flag, path]), capture_output=True, timeout=20).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _other_install(ctx):
    """Where TDBM already runs outside infra-TAK (its own installer puts it in STANDALONE_DIR), or ''."""
    where = _state(ctx, '{{index .Config.Labels "com.docker.compose.project.working_dir"}}')
    if where and os.path.realpath(where) != os.path.realpath(INSTALL_DIR):
        return where
    return STANDALONE_SITE if _test(ctx, '-f', STANDALONE_SITE) else ''


def _check_server(ctx, settings):
    """Stops a deploy that couldn't work, before anything is changed. Returns TAK Server's CoreConfig.xml."""
    if not (settings.get('fqdn') or '').strip():
        raise RuntimeError('infra-TAK has no domain set yet. Set one up under Caddy SSL first')
    other = _other_install(ctx)
    if other:
        raise RuntimeError(f'{PRODUCT} is already installed on this server by its own installer ({other}). Run the '
                           f'{PRODUCT} infra-TAK installer again: it moves that install and its data over')
    for flag, path in (('-f', f'{TAK_DIR}/CoreConfig.xml'), ('-d', f'{TAK_DIR}/certs/files')):
        if not _test(ctx, flag, path):          # Docker would make an empty folder in its place
            raise RuntimeError(f'{path} is not on this server. {PRODUCT} has to run on the server TAK Server runs on')
    return ctx['_read_priv'](f'{TAK_DIR}/CoreConfig.xml')


def _authentik(ctx, settings):
    """(address, access key) of Authentik's API, or ('', '')."""
    env = ctx['_get_authentik_env_value']
    token = env(settings, 'AUTHENTIK_TOKEN') or env(settings, 'AUTHENTIK_BOOTSTRAP_TOKEN')
    return (ctx['_get_authentik_api_url'](settings), token) if token else ('', '')


def _group_mode(ctx, coreconfig, ak_token):
    """How TAK Server gives its users their groups, as the app's own installer works it out:
    ('authentik' | 'file' | 'off', whether UserAuthenticationFile.xml is mounted)."""
    uaf = _test(ctx, '-f', f'{TAK_DIR}/UserAuthenticationFile.xml')
    ldap = re.search(r'<auth[^>]*default="ldap"', coreconfig, re.I) and re.search(r'<ldap[ >]', coreconfig, re.I)
    if ldap:
        mode = 'authentik' if ak_token else 'off'
    else:
        mode = 'file' if uaf else 'off'
    return mode, uaf and mode != 'off'


def _env_line(name, value):
    """NAME='value' as Docker Compose reads it: single quotes keep $ and # as they are."""
    value = str(value)
    if any(c in value for c in '\r\n\0'):
        raise RuntimeError(f'the value for {name} has a line break in it')
    if "'" not in value:
        return f"{name}='{value}'\n"
    return '%s="%s"\n' % (name, value.replace('\\', '\\\\').replace('"', '\\"').replace('$', '\\$'))


def _write_file(path, text, mode=0o600):
    tmp = path + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, 'w', encoding='utf-8') as fh:
        fh.write(text)
    os.replace(tmp, path)


def _proxy_secret(ctx):
    """The secret Caddy adds once Authentik let a visitor through, made once and saved in the console's settings
    before it is put to use."""
    s = ctx['load_settings']()
    secret = s.get(S_PROXY_SECRET) or ''
    if not re.fullmatch(r'[0-9a-f]{64}', secret):
        secret = secrets.token_hex(32)
        s[S_PROXY_SECRET] = secret
        ctx['save_settings'](s)
    return secret


def _make_data_dir():
    """The app's data folder. The container's user isn't the console's, and both have to write in it, so it is open
    to everyone inside INSTALL_DIR, which nobody but the console's user (and root) can enter."""
    os.chmod(INSTALL_DIR, 0o700)
    for d in (DATA_DIR, os.path.join(DATA_DIR, 'ctl')):
        if not os.path.isdir(d):
            os.mkdir(d)
            os.chmod(d, 0o777)


def _in_container(ctx, script, user, timeout=180, files=''):
    """Runs a short Python script in a throwaway container of the app, with the mounts it will have."""
    r = ctx['_broker_compose'](INSTALL_DIR, f'{files}run --rm --no-deps -T --user {user} {PROJECT} python -c '
                               + shlex.quote(script), timeout=timeout)
    if not _ok(r):
        raise RuntimeError(f'the check inside the container failed: {_output(r)[-400:]}')
    return (r.stdout or '').strip()


def _own_data(ctx, owner):
    """Gives the data folder's files to the user the container runs as (they may come from an earlier install that ran
    as somebody else), and leaves the folder itself open to the console, which reads the app's requests there."""
    path = os.path.join(INSTALL_DIR, '.own-data.yml')
    _write_file(path, f'services:\n  {PROJECT}:\n    cap_add: [CHOWN, DAC_OVERRIDE, FOWNER]\n', 0o644)
    script = ('import os,subprocess\n'
              f'subprocess.run(["chown","-R","{owner}","/data"],check=True)\n'
              f'[(os.makedirs(d,exist_ok=True),os.chmod(d,0o777)) for d in {("/data", "/data/ctl")}]')
    try:
        _in_container(ctx, script, '0:0', 600, '-f docker-compose.yml -f docker-compose.override.yml -f .own-data.yml ')
    finally:
        os.remove(path)


_LOOK = '''
import json, os
from cryptography.hazmat.primitives.serialization import pkcs12
f = "/tak/certs/files"
def pw():
    try:
        with open(f + "/admin.p12", "rb") as fh:
            pkcs12.load_key_and_certificates(fh.read(), os.environ["TDBM_TAK_CERT_PASSWORD"].encode())
        return True
    except Exception:
        return False
print(json.dumps({"admin": os.path.isfile(f + "/admin.p12"), "password": pw()}))
'''


def _database(coreconfig):
    """(host, port) of the database TAK Server uses, from CoreConfig.xml."""
    m = re.search(r'<(?:\w+:)?connection\b[^>]*\burl="jdbc:postgresql://(\[[^\]"]+\]|[^/:?"]+)(?::(\d+))?/', coreconfig)
    if not m:
        raise RuntimeError("CoreConfig.xml doesn't say where TAK Server's database is")
    return m.group(1).strip('[]'), int(m.group(2) or 5432)


def _network(ctx, db_host):
    """(Docker network, name of TAK Server's container on it) when the database is a container that only its Docker
    network can see. ('', '') otherwise: the host's own network reaches it."""
    if not ctx['_tak_is_container']():
        return '', ''
    r = ctx['probe_run'](['docker', 'ps', '-q'], capture_output=True, text=True, timeout=20)
    ids = (getattr(r, 'stdout', '') or '').split()
    if not ids:
        return '', ''
    r = ctx['probe_run'](['docker', 'inspect', *ids], capture_output=True, text=True, timeout=30)
    try:
        containers = json.loads(r.stdout)
    except (ValueError, TypeError):
        return '', ''
    found, names = '', {}
    for c in containers:
        own = (c.get('Name') or '').lstrip('/')
        for net, cfg in ((c.get('NetworkSettings') or {}).get('Networks') or {}).items():
            names.setdefault(net, set()).add(own)
            known = {own, *((cfg or {}).get('Aliases') or []), *((cfg or {}).get('DNSNames') or [])}
            if db_host in known and net not in ('host', 'bridge', 'none'):
                found = found or net
    return found, 'takserver' if found and 'takserver' in names.get(found, ()) else ''


def _pgdata(ctx, db_host, network):
    """Where the database keeps its files on this server, or ''. TDBM only measures that disk's free space."""
    if network:
        r = ctx['probe_run'](['docker', 'inspect', '--format', '{{json .Mounts}}', 'takserver-db'], capture_output=True,
                             text=True, timeout=20)
    elif db_host not in ('127.0.0.1', 'localhost', '::1'):
        return ''
    try:
        out = ctx['_cot_pg_exec'](['psql', 'cot', '-Atc', 'SHOW data_directory'], timeout=20)
        folder = (out.stdout or '').strip() if out.returncode == 0 else ''
        if network and folder:
            mounts = [m for m in json.loads(r.stdout) if folder == m['Destination']
                      or folder.startswith(m['Destination'].rstrip('/') + '/')]
            best = max(mounts, key=lambda m: len(m['Destination']))
            folder = best['Source'] + folder[len(best['Destination'].rstrip('/')):]
    except Exception:  # noqa: BLE001 - without it TDBM only can't warn about that disk
        return ''
    return folder if re.fullmatch(r'/[A-Za-z0-9._/-]+', folder) and _test(ctx, '-d', folder) else ''


def _write_config(ctx, s, coreconfig, mode, uaf):
    """The app's settings file and what this server adds to its docker-compose.yml, as its own installer writes them."""
    ak_url, ak_token = _authentik(ctx, s)
    db_host, _port = _database(coreconfig)
    network, tak_host = _network(ctx, db_host)
    pgdata = _pgdata(ctx, db_host, network)
    if network:        # in a network of its own, 127.0.0.1 is the container itself
        ak_url = re.sub(r'//(127\.0\.0\.1|localhost)(?=[:/]|$)', '//host.docker.internal', ak_url)
    _write_file(ENV_FILE, "# Written by infra-TAK's module. Keep this file private: it holds passwords.\n" + ''.join(
        _env_line(k, v) for k, v in (
            ('TDBM_BIND', f'0.0.0.0:{PORT}' if network else f'127.0.0.1:{PORT}'), ('TDBM_TLS', ''),
            ('TDBM_BEHIND_PROXY', '1'), ('TDBM_DOMAIN', ctx['_get_service_domain'](s, KEY)), ('TDBM_AUTH', 'authentik'),
            ('TDBM_GROUPS', mode), ('TDBM_AK_URL', ak_url if mode == 'authentik' else ''),
            ('TDBM_AK_TOKEN', ak_token if mode == 'authentik' else ''),
            ('TDBM_TAK_API_HOST', tak_host or ('takserver' if network else '127.0.0.1')),
            ('TDBM_TAK_CERT_PASSWORD', ctx['_get_tak_cert_password'](s)),
            ('TDBM_TAK_CONTROL', '1' if s.get(S_TAK_CONTROL, True) else '0'),
            ('TDBM_PROXY_KEY', _proxy_secret(ctx)))))
    _write_file(os.path.join(INSTALL_DIR, '.env'), _env_line('TAK_REAL', os.path.realpath(TAK_DIR)))
    text = f"# Written by infra-TAK's module for this server.\nservices:\n  {PROJECT}:\n"
    if network:
        text += (f'    networks: [takserver_net]\n    ports: ["127.0.0.1:{PORT}:{PORT}"]\n'
                 '    extra_hosts: ["host.docker.internal:host-gateway"]\n')
    else:
        text += ("    network_mode: host   # reaches the database and TAK Server's admin port here; "
                 'listens on 127.0.0.1 only\n')
    volumes = []
    if uaf:
        volumes.append('${TAK_REAL:-/opt/tak}/UserAuthenticationFile.xml:/tak/UserAuthenticationFile.xml')
    for d in ('conf/retention', 'retention'):
        if _test(ctx, '-d', f'{TAK_DIR}/{d}'):
            volumes.append('${TAK_REAL:-/opt/tak}/%s:/tak/retention:ro' % d)
            break
    if _test(ctx, '-f', f'{TAK_DIR}/version.txt'):
        volumes.append('${TAK_REAL:-/opt/tak}/version.txt:/tak/version.txt:ro')
    if pgdata:
        volumes.append(f"{pgdata}:/pgdata:ro   # only to measure the database disk's free space")
    if volumes:
        text += '    volumes:\n' + ''.join(f'      - {v}\n' for v in volumes)
    if uaf:
        text += "    cap_add: [DAC_OVERRIDE]   # write TAK Server's user file (keeps its owner)\n"
    if network:
        text += f'networks:\n  takserver_net:\n    name: {json.dumps(network)}\n    external: true\n'
    _write_file(os.path.join(INSTALL_DIR, 'docker-compose.override.yml'), text, 0o644)
    return bool(pgdata)


def _set_up(ctx, coreconfig, say):
    """Builds the container with the settings this server needs."""
    s = ctx['load_settings']()
    _make_data_dir()
    mode, uaf = _group_mode(ctx, coreconfig, _authentik(ctx, s)[1])
    sees_disk = _write_config(ctx, s, coreconfig, mode, uaf)
    _build(ctx, say)
    _own_data(ctx, '0:0')
    look = json.loads(_in_container(ctx, _LOOK, '0:0'))
    say('✓ Built')
    if not look['admin'] or not look['password']:
        say("⚠ TAK Server's admin certificate (admin.p12) " + ("isn't there" if not look['admin'] else
            "doesn't open with the certificate password infra-TAK has") + ', so TDBM deletes Data Syncs in the database, '
            'and TAK Server notices only after a restart')
    if not sees_disk:
        say("⚠ TDBM can't see the disk the database is on. Watch its free space yourself before big restores")
    if mode == 'off':
        say("⚠ TAK Server's users and groups couldn't be reached, so changing them stays off")


_DB_CHECK = '''
from tdbm.db import Database
i = Database("/tak/CoreConfig.xml").info(fresh=True)
if not i["ok"]:
    print("FAIL", i.get("error", ""))
else:
    try:
        Database("/tak/CoreConfig.xml").tool("pg_dump"); tool = ""
    except Exception as e:
        tool = str(e)
    print("OK PostgreSQL %s, %.0f MB" % (i["version"].split()[0], i["size"] / 1048576)
          + (". Backups won't work: " + tool if tool else ""))
'''


def _after_start(ctx, say):
    _remove_old_images(ctx)
    r = ctx['_broker_compose'](INSTALL_DIR, f'exec -T {PROJECT} python -c ' + shlex.quote(_DB_CHECK), timeout=120)
    out = (r.stdout or '').strip()
    if out.startswith('OK '):
        say(('⚠' if "won't work" in out else '✓') + ' Database reached: ' + out[3:])
    else:
        say(f"⚠ TDBM can't reach the database yet: {out[5:] or _output(r)[-200:]}. Its Fix-It tab says what to do")


# --- stopping and starting TAK Server -----------------------------------------------------------------
# A restore stops and starts TAK Server, and the app has a Restart button. It leaves "<action> <id>" in ctl/request
# and waits for ctl/result. The app's own installer adds a systemd helper for it. Here the console does what that helper
# does. The container can write in that folder, so nothing in it is trusted: no link is followed, and only four actions
# are known.

CTL_DIR = os.path.join(DATA_DIR, 'ctl')


def _open_ctl():
    """The ctl folder, opened. The container could put a link to another folder in its place, so everything below
    works in the folder opened here, never by its path. None when there is no such folder yet."""
    try:
        return os.open(CTL_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None


def _take_request(ctl, limit):
    """What the request file says, up to limit bytes, and the file is gone. None when there is none."""
    try:
        os.stat('request', dir_fd=ctl, follow_symlinks=False)
    except FileNotFoundError:
        return None
    data = b''
    try:
        fd = os.open('request', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=ctl)
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                data = os.read(fd, limit)
        finally:
            os.close(fd)
    except OSError:
        pass
    os.remove('request', dir_fd=ctl)
    return data


def _answer(ctl, text):
    """A new file renamed into place, readable by the container's user."""
    tmp = f'result.{secrets.token_hex(8)}'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=ctl)
    with os.fdopen(fd, 'w', encoding='utf-8') as fh:
        fh.write(text)
        os.fchmod(fh.fileno(), 0o644)
    os.replace(tmp, 'result', src_dir_fd=ctl, dst_dir_fd=ctl)


def _handle_control(ctx, ctl, data):
    m = re.fullmatch(rb'(stop|start|restart|status) ([0-9a-f]{32})\s*', data or b'')
    if not m or not ctx['load_settings']().get(S_TAK_CONTROL, True):
        return
    action, rid = m.group(1).decode(), m.group(2).decode()
    container = ctx['_tak_is_container']()
    if action == 'status':
        argv = (['docker', 'inspect', '-f', '{{.State.Status}}', 'takserver'] if container
                else ['systemctl', 'is-active', 'takserver'])
    else:
        argv = ['docker' if container else 'systemctl', action, 'takserver']
    try:
        r = subprocess.run(ctx['_sudo_wrap'](argv), capture_output=True, text=True, timeout=300)
        rc, out = (0 if action == 'status' else r.returncode), (r.stdout or '') + (r.stderr or '')
    except subprocess.TimeoutExpired:
        rc, out = 124, 'no answer within 5 minutes'
    if action != 'status':
        _say(f'TDBM asked: {action} TAK Server (exit {rc})')
    _answer(ctl, f'{rid} {rc}\n{out.strip()[:2000]}\n')


def _ctl_round(ctx):
    ctl = _open_ctl()
    if ctl is None:
        return
    try:
        data = _take_request(ctl, 200)
        if data is not None and ctx['load_settings']().get(S_ENABLED):
            _handle_control(ctx, ctl, data)
    finally:
        os.close(ctl)


def _watch(ctx):
    while True:
        try:
            _ctl_round(ctx)
        except Exception as e:  # noqa: BLE001 - the watch must go on
            _say(f'A request to stop or start TAK Server could not be handled: {str(e)[:200]}')
            time.sleep(30)
        time.sleep(1)


# --- building and starting ----------------------------------------------------------------------------

def _healthy():
    import urllib.request
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f'http://127.0.0.1:{PORT}/healthz', timeout=5) as r:
            return r.status == 200 and r.read(64).startswith(b'ok')
    except Exception:  # noqa: BLE001
        return False


def _wait_healthy(ctx, seconds=120):
    end = time.time() + seconds
    while time.time() < end:
        if _state(ctx, '{{.State.Running}}') == 'true' and _healthy():
            return True
        time.sleep(2)
    return False


def _remove_old_images(ctx):
    """Images of earlier versions aren't needed once this one runs. A failure here doesn't matter."""
    r = ctx['probe_run'](['docker', 'images', '--format', '{{.Repository}}:{{.Tag}}'], capture_output=True, text=True,
                         timeout=20)
    now = _state(ctx, '{{.Config.Image}}')
    for image in (getattr(r, 'stdout', '') or '').split():
        if now and image.startswith(PROJECT + ':') and image != now:
            ctx['probe_run'](['docker', 'rmi', image], capture_output=True, text=True, timeout=60)


def _build(ctx, say):
    """From the newest base image and with no cached layers, which would keep old security fixes."""
    if not _compose(ctx, 'build --pull --no-cache', 1800, say):
        raise RuntimeError('docker compose build failed')


def _start(ctx, say):
    if not _compose(ctx, 'up -d --force-recreate', 300, say):
        raise RuntimeError('docker compose up failed')
    if not _wait_healthy(ctx):
        raise RuntimeError(f'the container did not become healthy in time (it is '
                           f'{_state(ctx, "{{.State.Status}}") or "not found"}). Its own log: docker logs {PROJECT}')


def _publish(ctx, settings):
    # generate_caddyfile() puts S_PROXY_SECRET after the Authentik check (app.py _tdbm_proxy_token), in the
    # Caddyfile or, where Caddy's secrets are kept out of it, in Caddy's own file, as it does the console's.
    ctx['generate_caddyfile'](settings)
    if ctx['_caddy_reload'](plog=_plog) is False:
        raise RuntimeError("Caddy didn't load the new web address (the lines above and `journalctl -u caddy` say why)")
    _, token = _authentik(ctx, settings)
    if not token:
        raise RuntimeError("Authentik's access key was not found, so nobody could sign in. Deploy Authentik first")
    _plog('Setting up the sign-in in Authentik')
    if not ctx['_ensure_authentik_tdbm_app'](settings['fqdn'].strip(), token, plog=_plog, settings=settings):
        raise RuntimeError("the sign-in couldn't be set up in Authentik (the lines above say why)")


def _unpublish(ctx):
    """After a Deploy that got as far as publishing and failed there: no address without a sign-in, and the card shows
    Deploy again."""
    s = ctx['load_settings']()
    s.pop(S_ENABLED, None)
    ctx['save_settings'](s)
    try:
        ctx['generate_caddyfile'](s)
        ctx['_caddy_reload'](plog=_plog)
    except Exception as e:  # noqa: BLE001 - the first error is the one to show
        _plog(f'Its web address could not be taken out of Caddy: {e}')


# --- the module ---------------------------------------------------------------------------------------

def detect(ctx):
    try:
        s = ctx['load_settings']()
        # Only the container this module started counts. The app's own installer uses the same container name, and
        # taking that one for ours would publish a second site for the same address, which Caddy refuses.
        state, _, where = _state(ctx, '{{.State.Running}} {{index .Config.Labels '
                                      '"com.docker.compose.project.working_dir"}}').partition(' ')
        running = state == 'true' and os.path.realpath(where) == os.path.realpath(INSTALL_DIR)
        return {'installed': bool(s.get(S_ENABLED)), 'running': running}
    except Exception:  # noqa: BLE001 - detect must never raise
        return {'installed': False, 'running': False}


def deploy(ctx, job, params):
    try:
        s = ctx['load_settings']()
        _plog('━━━ Step 1/5: Checking this server ━━━')
        coreconfig = _check_server(ctx, s)
        if not _authentik(ctx, s)[1]:
            raise RuntimeError("Authentik's access key was not found. Deploy Authentik in infra-TAK first")
        rc, _version = ctx['_docker_probe']()
        if rc != 0:
            _plog('Docker is not installed: installing it')
            if not ctx['_install_docker_engine'](plog=_plog):
                raise RuntimeError('Docker could not be installed')
        _plog('✓ TAK Server, Authentik and Docker are here')
        _plog(f'━━━ Step 2/5: Fetching {PRODUCT} {TAG} ({SHA[:7]}) ━━━')
        _checkout_pin()
        _plog('✓ Fetched')
        s = ctx['load_settings']()
        s[S_TAK_CONTROL] = (params or {}).get('tak_control') is not False
        ctx['save_settings'](s)
        _plog('━━━ Step 3/5: Building the container (a few minutes) ━━━')
        _set_up(ctx, coreconfig, _plog)
        _plog('━━━ Step 4/5: Starting it ━━━')
        _start(ctx, _plog)
        _note_built(SHA)
        _after_start(ctx, _plog)
        _plog('✓ Running and healthy')
        _plog('━━━ Step 5/5: Publishing the page ━━━')
        s = ctx['load_settings']()
        s.update({S_ENABLED: True, S_COMMIT: SHA[:7]})
        ctx['save_settings'](s)
        try:
            _publish(ctx, s)
        except Exception:
            _unpublish(ctx)
            raise
        _plog(f'✓ Done. Open https://{ctx["_get_service_domain"](s, KEY)} and sign in with your Authentik admin account.')
        job.update({'running': False, 'complete': True, 'error': False})
    except Exception as e:  # noqa: BLE001
        _plog(f'✗ Deploy failed: {e}')
        job.update({'running': False, 'error': True})


def uninstall(ctx, job, params):
    """Idempotent. The data folder (backups, history, audit log and settings) is kept
    unless purge_data is set, so a new Deploy carries on where it left off."""
    steps = []
    purge = bool((params or {}).get('purge_data'))
    s = ctx['load_settings']()
    if os.path.isfile(os.path.join(INSTALL_DIR, 'docker-compose.yml')) and os.path.isfile(ENV_FILE):
        if purge:      # the files belong to the container's user, so they are deleted from inside it
            _compose(ctx, f'run --rm --no-deps -T {PROJECT} find /data -mindepth 1 -delete', 600)
            steps.append('Deleted its data')
        if not _compose(ctx, 'down', 120):
            return {'success': False, 'steps': steps, 'error': 'The container could not be stopped, so nothing else was '
                    f'removed. See: docker logs {PROJECT}'}
        steps.append('Stopped and removed the container' + ('' if purge else f' (its data is kept in {DATA_DIR})'))
    for k in SETTINGS_KEYS:
        s.pop(k, None)
    ctx['save_settings'](s)
    steps.append('Cleared its settings')
    ctx['generate_caddyfile'](s)
    ctx['_caddy_reload']()
    steps.append('Removed its web address from Caddy')
    try:
        ctx['_deregister_authentik_proxy_app'](s, AUTHENTIK_SLUG, AUTHENTIK_PROVIDER)
        steps.append('Removed its Authentik application')
    except Exception as e:  # noqa: BLE001
        steps.append(f'Authentik application not removed: {e}')
    if os.path.isfile(ENV_FILE):       # it holds TAK Server's certificate password and Authentik's access key
        os.remove(ENV_FILE)
    return {'success': True, 'steps': steps}


def get_version_info(ctx, fresh=False):
    """What the cards and the page show: the version running, the newest release on GitHub, and whether Update has
    something to install. After an uploaded update file, 'uploaded' names it. fresh asks GitHub again now."""
    head = _head()
    built = _built()
    up = _uploaded()
    version = _code_version()
    code_commit = (up.get('commit') if up else head) or ''
    rel = _latest_release(fresh)
    newer = bool(rel and _version_tuple(rel['version']) > _version_tuple(version))
    other_build = bool(rel and rel['version'] == version and code_commit != rel['commit'])
    with _release_lock:
        checked, why = _release['ts'], _release['why']
    return {
        # The console's cards put their own "v" in front of a version, so it is given as "1.0.0".
        'version': version or code_commit[:7] or None,
        'commit': code_commit[:7],
        'channel': CHANNEL,
        'uploaded': {'file': up.get('file') or '', 'at': up.get('at')} if up else None,
        'unfinished_update': (built != _upload_id(up)) if up else bool(built and head and built != head),
        'latest': rel['version'] if rel else None,
        'latest_tag': rel['tag'] if rel else None,
        'latest_commit': rel['commit'][:7] if rel else None,
        'update_available': newer or other_build,
        'ahead': bool(rel and _version_tuple(version) > _version_tuple(rel['version'])),
        'checked_at': checked or None,
        'check_problem': None if rel else _why_no_release(),
    }


def _finish_update(ctx, say, built, commit):
    """What an update does once the new code is built: start it, and publish it again."""
    say('━━━ Step 4/5: Restarting it ━━━')
    _start(ctx, say)
    _note_built(built)
    _after_start(ctx, say)
    say('✓ Running and healthy')
    say('━━━ Step 5/5: Publishing the page ━━━')
    s = ctx['load_settings']()
    s[S_COMMIT] = commit[:7] or 'upload'
    ctx['save_settings'](s)
    _publish(ctx, s)


def _run_update(ctx):
    def say(msg):
        _update['log'].append(msg)
        _plog(msg)
    try:
        say(f'━━━ Step 1/5: Asking GitHub for the newest {PRODUCT} release ━━━')
        rel = _latest_release(fresh=True)
        if not rel:
            raise RuntimeError(f'{_why_no_release()}. Nothing was changed.')
        have = _code_version()
        if have and _version_tuple(have) > _version_tuple(rel['version']):
            raise RuntimeError(f'this server runs version {have}, which is newer than the newest release '
                               f'({rel["version"]}). Nothing was changed.')
        say(f'✓ The newest release is {rel["tag"]} (commit {rel["commit"][:7]})')
        say(f'━━━ Step 2/5: Fetching {rel["tag"]} ━━━')
        coreconfig = _check_server(ctx, ctx['load_settings']())
        _checkout_release(rel)
        say(f'✓ The code is at {rel["tag"]} ({rel["commit"][:7]})')
        say('━━━ Step 3/5: Building the container (a few minutes) ━━━')
        _set_up(ctx, coreconfig, say)
        _finish_update(ctx, say, rel['commit'], rel['commit'])
        say(f'✓ {NAME} updated to {rel["tag"]} ({rel["commit"][:7]})')
        _update.update({'running': False, 'complete': True, 'error': False, 'finished': time.time()})
    except Exception as e:  # noqa: BLE001
        say(f'✗ Update failed: {e}')
        _update.update({'running': False, 'complete': False, 'error': str(e) or True, 'finished': time.time()})


def _run_update_recorded(ctx):
    """_run_update, with its outcome recorded through infra-TAK's own record of module updates (as TAK Video
    Restreamer does), so the page can still say why an update failed after the console restarts."""
    start, finish = ctx.get('mod_result_start'), ctx.get('tracked_finish')
    if callable(start):
        with _release_lock:
            rel = _release['release']
        start(KEY, 'update', _code_version() or _head()[:7], (rel or {}).get('version') or 'newest release')
    exc = None
    try:
        _run_update(ctx)
    except Exception as e:  # noqa: BLE001 - _run_update catches its own; this is for the record only
        exc = e
        raise
    finally:
        if callable(finish):
            finish(KEY, _update, _update.get('log'), exc=exc)


# --- updating from an uploaded file ---------------------------------------------------------------------
# The manual update: the admin uploads the app's update file (the .tar.gz that git archive makes, such as a release's
# "Source code (tar.gz)" on GitHub), and it is put in place of the code and built, as Update does with the newest
# release. The app's data and settings files stay where they are.

# what stays in INSTALL_DIR
KEEP = ('.git', '.env', '.built-commit', 'data', f'{PROJECT}.env', 'docker-compose.override.yml')
REQUIRED = ('docker-compose.yml', 'Dockerfile', 'requirements.txt', f'{PACKAGE}/__init__.py', f'{PACKAGE}/web.py')


def _uploaded():
    """What UPLOADED_FILE says about the code in INSTALL_DIR ({'file', 'sha256', 'commit', 'at'}), or None when
    the code came from git (Deploy or Update)."""
    try:
        with open(UPLOADED_FILE, encoding='utf-8') as fh:
            up = json.load(fh)
        return up if isinstance(up, dict) and up.get('sha256') else None
    except (OSError, ValueError):
        return None


def _upload_id(up):
    """What .built-commit holds once an uploaded update file's code is built: its commit, when the file says."""
    return up.get('commit') or 'upload-' + up['sha256'][:16]


def _check_update_file(tf):
    """Reads an uploaded update file through before anything in it is used. It must be the app's code in one
    folder, with only plain files and folders: no links, no names that climb out of the folder. Returns the
    folder's name, the entries, and the commit git archive wrote into it ('' if it has none)."""
    entries, top, total = [], None, 0
    for m in tf:
        if len(entries) >= MAX_FILES:
            raise ValueError(f'it has more than {MAX_FILES} files, so it is not an update file')
        name = m.name.rstrip('/')
        parts = name.split('/')
        if name.startswith('/') or '\\' in name or any(p in ('', '.', '..') for p in parts):
            raise ValueError(f'it has a file name that points outside its folder ({name[:80]})')
        if not (m.isfile() or m.isdir()):
            raise ValueError(f'it has a link or a special file ({name[:80]}), which an update file never has')
        if top is None:
            top = parts[0]
        if parts[0] != top or (len(parts) == 1 and not m.isdir()):
            raise ValueError('its files are not all in one folder, as they are in an update file')
        if len(parts) > 1 and parts[1] in KEEP + ('.uploaded',):
            raise ValueError(f'it has {parts[1]} in it, which an update file never has')
        total += m.size
        if total > MAX_UNPACKED:
            raise ValueError(f'it unpacks to more than {MAX_UNPACKED // 2 ** 20} MB, so it is not an update file')
        entries.append(m)
    files = {m.name: m for m in entries if m.isfile()}
    missing = [r for r in REQUIRED if f'{top}/{r}' not in files]
    if missing:
        raise ValueError(f'it is not {PRODUCT} (it has no ' + ', '.join(missing) + ')')
    compose = tf.extractfile(files[f'{top}/docker-compose.yml']).read(65536).decode('utf-8', 'replace')
    if not re.search(rf'(?m)^name:\s*{re.escape(PROJECT)}\s*$', compose):
        raise ValueError(f'its docker-compose.yml is not named {PROJECT}, as {PRODUCT}\'s is')
    commit = tf.pax_headers.get('comment', '')
    return top, entries, commit if re.fullmatch(r'[0-9a-f]{40}', commit) else ''


def _unpack(tf, entries, dest):
    """The checked entries, written under dest without the folder they came in (files 644, or 755 if executable)."""
    for m in entries:
        rel = m.name.rstrip('/').partition('/')[2]
        target = os.path.join(dest, *rel.split('/')) if rel else dest
        if m.isdir():
            os.makedirs(target, exist_ok=True)
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with tf.extractfile(m) as src, open(target, 'xb') as out:     # 'x': the same name twice is refused
            shutil.copyfileobj(src, out)
        os.chmod(target, 0o755 if m.mode & 0o111 else 0o644)


def _swap_in(new_dir, old_dir):
    """Moves the code in INSTALL_DIR (all but KEEP) to old_dir, and new_dir's into its place."""
    os.mkdir(old_dir)
    for name in os.listdir(INSTALL_DIR):
        if name not in KEEP:
            os.replace(os.path.join(INSTALL_DIR, name), os.path.join(old_dir, name))
    for name in os.listdir(new_dir):
        os.replace(os.path.join(new_dir, name), os.path.join(INSTALL_DIR, name))


def _swap_back(old_dir):
    """Puts the code _swap_in moved aside back in INSTALL_DIR."""
    for name in os.listdir(INSTALL_DIR):
        if name not in KEEP:
            path = os.path.join(INSTALL_DIR, name)
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
    for name in os.listdir(old_dir):
        os.replace(os.path.join(old_dir, name), os.path.join(INSTALL_DIR, name))
    os.rmdir(old_dir)


def _sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for block in iter(lambda: fh.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def _run_upload(ctx, path, filename):
    def say(msg):
        _update['log'].append(msg)
        _plog(msg)
    new_dir, old_dir = INSTALL_DIR + '.upload-new', INSTALL_DIR + '.upload-old'
    swapped = False
    try:
        say(f'━━━ Step 1/5: Checking the update file {filename} ━━━')
        coreconfig = _check_server(ctx, ctx['load_settings']())
        try:
            with tarfile.open(path, 'r:gz') as tf:
                top, entries, commit = _check_update_file(tf)
                for d in (new_dir, old_dir):
                    shutil.rmtree(d, ignore_errors=True)
                os.mkdir(new_dir)
                _unpack(tf, entries, new_dir)
        except (tarfile.TarError, EOFError, OSError, ValueError) as e:
            raise RuntimeError(f'{filename} was not used: {e}') from None
        up = {'file': filename, 'sha256': _sha256(path), 'commit': commit, 'at': time.time()}
        say(f'✓ It is {PRODUCT} ({len(entries)} files), '
            + (f'commit {commit[:7]}' if commit else "though the file doesn't say which commit"))
        say('━━━ Step 2/5: Putting the new code in place ━━━')
        swapped = True
        _swap_in(new_dir, old_dir)
        with open(UPLOADED_FILE, 'w', encoding='utf-8') as fh:
            json.dump(up, fh)
        say('✓ In place. Its data stays as it is')
        say('━━━ Step 3/5: Building the container (a few minutes) ━━━')
        _set_up(ctx, coreconfig, say)
        swapped = False
        shutil.rmtree(old_dir, ignore_errors=True)
        _finish_update(ctx, say, _upload_id(up), commit)
        say(f'✓ {NAME} updated from {filename}' + (f' ({commit[:7]})' if commit else ''))
        _update.update({'running': False, 'complete': True, 'error': False, 'finished': time.time()})
    except Exception as e:  # noqa: BLE001
        if swapped:
            try:
                _swap_back(old_dir)
                say('The code that was there is back in place, and the container that ran before still runs')
            except Exception as e2:  # noqa: BLE001
                say(f'The code that was there could not be put back: {e2}. It is in {old_dir}')
        say(f'✗ Update failed: {e}')
        _update.update({'running': False, 'complete': False, 'error': str(e) or True, 'finished': time.time()})
    finally:
        shutil.rmtree(new_dir, ignore_errors=True)
        try:
            os.remove(path)
        except OSError:
            pass


def _run_upload_recorded(ctx, path, filename):
    """_run_upload, recorded in infra-TAK's record of module updates like Update."""
    start, finish = ctx.get('mod_result_start'), ctx.get('tracked_finish')
    if callable(start):
        start(KEY, 'update', _built()[:7] or _head()[:7], 'upload')
    exc = None
    try:
        _run_upload(ctx, path, filename)
    except Exception as e:  # noqa: BLE001 - _run_upload catches its own; this is for the record only
        exc = e
        raise
    finally:
        if callable(finish):
            finish(KEY, _update, _update.get('log'), exc=exc)


def register(ctx):
    from flask import jsonify, request

    def status_view():
        return jsonify({'container': _state(ctx, '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}'),
                        'version': get_version_info(ctx)})

    def logs_view():
        try:
            r = ctx['probe_run'](['docker', 'logs', '--tail', '200', PROJECT], capture_output=True, text=True,
                                 errors='replace', timeout=15)
            lines = ((getattr(r, 'stdout', '') or '') + (getattr(r, 'stderr', '') or '')).splitlines()
        except Exception as e:  # noqa: BLE001
            lines = [f'The log could not be read: {e}']
        return jsonify({'lines': lines[-200:]})

    def update_view():
        # Only the console's own page sends JSON. A form posted from another web site can't, so it can't
        # start an update behind the admin's back.
        if not request.is_json:
            return jsonify({'started': False, 'error': 'Send this from the console page'}), 415
        with _update_lock:
            if _update['running']:
                return jsonify({'started': False, 'error': 'An update is already running'}), 409
            _update.update({'running': True, 'complete': False, 'error': False, 'log': [], 'finished': None})
        threading.Thread(target=_run_update_recorded, args=(ctx,), daemon=True, name=f'{KEY}-update').start()
        return jsonify({'started': True})

    def upload_view():
        # The console's page adds this header. A form posted from another web site can't, so it can't start an
        # update behind the admin's back.
        if request.headers.get('X-Module-Upload') != '1':
            return jsonify({'started': False, 'error': 'Send this from the console page'}), 400
        if not os.path.isfile(os.path.join(INSTALL_DIR, 'docker-compose.yml')):
            return jsonify({'started': False, 'error': f'Deploy {NAME} first'}), 409
        size = request.content_length
        if not size or size > MAX_UPLOAD + 65536:
            return jsonify({'started': False, 'error': f'An update file is at most {MAX_UPLOAD // 2 ** 20} MB'}), 413
        f = request.files.get('file')
        filename = os.path.basename((f.filename if f else '') or '')[-120:]
        if not filename.lower().endswith('.tar.gz'):
            return jsonify({'started': False, 'error': 'Choose the update file that ends in .tar.gz'}), 400
        with _update_lock:
            if _update['running']:
                return jsonify({'started': False, 'error': 'An update is already running'}), 409
            _update.update({'running': True, 'complete': False, 'error': False, 'log': [], 'finished': None})
        path = INSTALL_DIR + '.upload.tar.gz'
        try:
            f.save(path)
        except Exception as e:  # noqa: BLE001
            _update.update({'running': False, 'error': str(e) or True, 'finished': time.time(),
                            'log': [f'✗ The file could not be saved: {e}']})
            return jsonify({'started': False, 'error': f'The file could not be saved: {e}'}), 500
        threading.Thread(target=_run_upload_recorded, args=(ctx, path, filename), daemon=True,
                         name=f'{KEY}-upload').start()
        return jsonify({'started': True})

    def version_view():
        # The page's Check button: asks GitHub again now, as Remote Assist's does.
        return jsonify(get_version_info(ctx, fresh=request.args.get('fresh') == '1'))

    def update_status_view():
        return jsonify({**{k: _update.get(k) for k in ('running', 'complete', 'error', 'finished')},
                        'log': list(_update['log'])})

    from . import register_module
    register_module({
        'key': KEY,
        'name': NAME,
        'description': 'Back up, restore, clean up and fix TAK Server\'s database',
        'icon': '\U0001F5C4',
        'icon_data': ICON,          # the cards show it beside the name (infra-TAK's icon_data slot, as Wazuh's)
        'route': '/tdbm',
        'template': 'tdbm.html',
        'priority': 18,
        'requires_modules': ['takserver', 'authentik'],
        'detect': detect,
        'deploy': deploy,
        'uninstall': uninstall,
        'control_map': {
            'start': lambda c: _compose_argv('up', '-d'),
            'stop': lambda c: _compose_argv('stop'),
            'restart': lambda c: _compose_argv('restart'),
        },
        'extra_routes': [
            {'url': f'/api/{KEY}/status', 'methods': ['GET'], 'endpoint': f'{KEY}_status', 'view': status_view},
            {'url': f'/api/{KEY}/logs', 'methods': ['GET'], 'endpoint': f'{KEY}_logs', 'view': logs_view},
            {'url': f'/api/{KEY}/update', 'methods': ['POST'], 'endpoint': f'{KEY}_update', 'view': update_view},
            {'url': f'/api/{KEY}/version', 'methods': ['GET'], 'endpoint': f'{KEY}_version', 'view': version_view},
            {'url': f'/api/{KEY}/update-status', 'methods': ['GET'], 'endpoint': f'{KEY}_update_status',
             'view': update_status_view},
            {'url': f'/api/{KEY}/upload', 'methods': ['POST'], 'endpoint': f'{KEY}_upload', 'view': upload_view},
        ],
        'ports': [],
        'service_units': [],
        'settings_keys': SETTINGS_KEYS,
    })
    threading.Thread(target=_watch, args=(ctx,), daemon=True, name=f'{KEY}-requests').start()
