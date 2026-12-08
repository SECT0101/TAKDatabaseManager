# SPDX-License-Identifier: AGPL-3.0-or-later
"""TAK Server groups and role of a certificate's user, on infra-TAK.

infra-TAK runs TAK Server with LDAP from Authentik (CoreConfig <auth default="ldap" x509groups="true">,
groupNameExtractorRegex "cn=tak_(.*?)"). For a client certificate TAK looks up the Authentik user
whose user name is the certificate's CN, and:
    groups (channels)  = that user's Authentik groups named tak_<Channel>
    TAK Server admin   = membership in tak_ROLE_ADMIN
So changing a certificate's groups or role = changing that user's tak_ group memberships in
Authentik, then asking TAK Server to look the user up again (POST /Marti/api/groups/update, as
TAK Portal does after a group edit) so live connections get the change without reconnecting.
"""
import json
import re
import urllib.error
import urllib.parse
import urllib.request

PREFIX = 'tak_'
ADMIN_GROUP = 'tak_ROLE_ADMIN'
# accounts infra-TAK itself runs on: never edited from here
PROTECTED = re.compile(r'^(admin|webadmin|akadmin|adm_.*|ak-outpost-.*|infratak.*|cloudtak-svc.*|takserver.*)$', re.I)


class AccessError(Exception):
    pass


class Authentik:
    def __init__(self, url, token):
        self.url = (url or '').rstrip('/')
        self.token = token or ''

    @property
    def available(self):
        return bool(self.url and self.token)

    def _call(self, method, path, body=None):
        req = urllib.request.Request(self.url + '/api/v3/' + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={'Authorization': 'Bearer ' + self.token, 'Accept': 'application/json',
                                              'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raise AccessError('Authentik answered HTTP %d on %s' % (e.code, path.split('?')[0]))
        except OSError as e:
            raise AccessError('Authentik cannot be reached: %s' % e)

    def _all(self, path):
        out, page = [], 1
        while True:
            sep = '&' if '?' in path else '?'
            d = self._call('GET', '%s%spage=%d&page_size=200' % (path, sep, page))
            out += d.get('results') or []
            if not (d.get('pagination') or {}).get('next'):
                return out
            page += 1

    def tak_groups(self):
        """All tak_ groups: {name: pk}."""
        return {g['name']: g['pk'] for g in self._all('core/groups/?search=' + PREFIX)
                if (g.get('name') or '').startswith(PREFIX)}

    def user(self, username):
        """The Authentik user TAK Server's LDAP lookup finds for this name. LDAP compares names
        without regard to case, so this does too (TAK Portal does not always keep the case)."""
        want = (username or '').lower()
        q = urllib.parse.quote(username, safe='')
        for path in ('core/users/?username=%s&include_groups=true' % q,
                     'core/users/?search=%s&include_groups=true' % q):
            for u in self._all(path):
                if (u.get('username') or '').lower() == want:
                    return u
        return None

    def users(self):
        """Every Authentik user with their tak_ groups."""
        return self._all('core/users/?include_groups=true')

    @staticmethod
    def group_names(u):
        return {g.get('name') for g in (u.get('groups_obj') or []) if g.get('name')}

    def add(self, group_pk, user_pk):
        self._call('POST', 'core/groups/%s/add_user/' % group_pk, {'pk': user_pk})

    def remove(self, group_pk, user_pk):
        self._call('POST', 'core/groups/%s/remove_user/' % group_pk, {'pk': user_pk})


_DIR_RE = re.compile(r'^(.+?)_(READ|WRITE)$', re.I)


def split(name):
    """A channel name without the tak_ prefix as (channel, direction): TAK Portal's X_READ is
    channel X read only ('out': TAK Server sends to the user), X_WRITE is write only ('in')."""
    m = _DIR_RE.match(name)
    if not m:
        return name, 'both'
    return m.group(1), 'out' if m.group(2).upper() == 'READ' else 'in'


def to_dirs(names):
    """{channel: 'both'|'in'|'out'} for a set of channel names (prefix already stripped)."""
    out = {}
    for n in names:
        base, d = split(n)
        prev = out.get(base)
        out[base] = d if prev in (None, d) else 'both'
    return out


def variants(groups):
    """{channel: {'both': group or None, 'in': ..., 'out': ...}} of the tak_ groups that exist."""
    out = {}
    for g in groups:
        if g == ADMIN_GROUP:
            continue
        base, d = split(g[len(PREFIX):])
        out.setdefault(base, {'both': None, 'in': None, 'out': None})[d] = g
    return out


def state(ak, cn):
    """What TAK Server gives this certificate's user. Raises AccessError."""
    if not ak.available:
        raise AccessError('Editing TAK Server access is not set up on this server.')
    groups = ak.tak_groups()
    channels = sorted((n[len(PREFIX):] for n in groups if n != ADMIN_GROUP), key=str.lower)
    var = variants(groups)
    out = {'cn': cn, 'channels': channels, 'user': False, 'protected': False, 'groups': [], 'admin': False,
           'bases': sorted(var, key=str.lower), 'variants': {k: [d for d, g in v.items() if g] for k, v in var.items()},
           'dirs': {}}
    if PROTECTED.match(cn or ''):
        out['protected'] = True
        return out
    u = ak.user(cn)
    if not u:
        return out
    names = ak.group_names(u)
    out['username'] = u.get('username')
    if is_system(u):
        out['protected'] = True      # infra-TAK / Authentik service accounts
    out.update({'user': True, 'active': bool(u.get('is_active', True)),
                'groups': sorted((n[len(PREFIX):] for n in names if n.startswith(PREFIX) and n != ADMIN_GROUP), key=str.lower),
                'admin': ADMIN_GROUP in names})
    out['dirs'] = to_dirs(out['groups'])
    return out


def apply(ak, cn, channels, admin):
    """Sets the user's tak_ groups to exactly `channels` (+ tak_ROLE_ADMIN when admin).
    Returns {'added': [...], 'removed': [...]}. Raises AccessError."""
    st = state(ak, cn)
    if st['protected']:
        raise AccessError('%s is an account infra-TAK or Authentik manages; change it in Authentik.' % cn)
    if not st['user']:
        raise AccessError('There is no Authentik user named %s. Create the user (for example in TAK Portal) first.' % cn)
    groups = ak.tak_groups()
    want = {PREFIX + c for c in channels or [] if PREFIX + c in groups and PREFIX + c != ADMIN_GROUP}
    if admin:
        if ADMIN_GROUP not in groups:
            raise AccessError('The %s group does not exist in Authentik.' % ADMIN_GROUP)
        want.add(ADMIN_GROUP)
    u = ak.user(cn)
    if not u:
        raise AccessError('There is no Authentik user named %s.' % cn)
    have = {n for n in ak.group_names(u) if n.startswith(PREFIX)}
    added, removed = sorted(want - have), sorted(have - want)
    for n in added:
        ak.add(groups[n], u['pk'])
    for n in removed:
        if n in groups:
            ak.remove(groups[n], u['pk'])
    return {'added': added, 'removed': removed}


def apply_dirs(ak, cn, dirs, admin):
    """Sets the user's tak_ groups from {channel: 'both'|'in'|'out'} (+ tak_ROLE_ADMIN when
    admin). A direction is given with the channel's own group (both), or TAK Portal's
    tak_<channel>_READ (out) / _WRITE (in) groups; one that does not exist yet is made.
    Returns {'added', 'removed', 'created'}. Raises AccessError."""
    st = state(ak, cn)
    if st['protected']:
        raise AccessError('%s is an account infra-TAK or Authentik manages; change it in Authentik.' % cn)
    if not st['user']:
        raise AccessError('There is no Authentik user named %s. Create the user (for example in TAK Portal) first.' % cn)
    groups = ak.tak_groups()
    var = variants(groups)
    want, created = set(), []

    def need(name):
        if name not in groups:
            if not re.match(r'^[^<>&"\x00-\x1f]{1,120}$', name):
                raise AccessError('Not a usable group name: %s' % name)
            g = ak._call('POST', 'core/groups/', {'name': name, 'is_superuser': False,
                                                   'attributes': {'created_by': 'TDBM'}})
            groups[name] = g['pk']
            created.append(name)
        want.add(name)
    for ch, d in (dirs or {}).items():
        ch = (ch or '').strip()
        if not ch or d not in ('both', 'in', 'out'):
            continue
        v = var.get(ch, {'both': None, 'in': None, 'out': None})
        if d == 'both':
            if v['both'] or not (v['in'] or v['out']):
                need(v['both'] or PREFIX + ch)
            else:   # TAK Portal style channel: read + write
                need(v['out'] or PREFIX + ch + '_READ')
                need(v['in'] or PREFIX + ch + '_WRITE')
        else:
            need(v[d] or PREFIX + ch + ('_READ' if d == 'out' else '_WRITE'))
    if admin:
        if ADMIN_GROUP not in groups:
            raise AccessError('The %s group does not exist in Authentik.' % ADMIN_GROUP)
        want.add(ADMIN_GROUP)
    u = ak.user(cn)
    have = {n for n in ak.group_names(u) if n.startswith(PREFIX)}
    added, removed = sorted(want - have), sorted(have - want)
    for n in added:
        ak.add(groups[n], u['pk'])
    for n in removed:
        if n in groups:
            ak.remove(groups[n], u['pk'])
    return {'added': added, 'removed': removed, 'created': created}


def create_user(ak, cn):
    """A certificate-only Authentik user (no password) named like the certificate, so TAK Server's
    LDAP lookup finds it. Returns True when made, False when it already existed. Raises AccessError."""
    if PROTECTED.match(cn or ''):
        raise AccessError('%s is an account infra-TAK or Authentik manages.' % cn)
    if ak.user(cn):
        return False
    ak._call('POST', 'core/users/', {'username': cn, 'name': cn, 'is_active': True, 'path': 'users',
                                      'attributes': {'created_by': 'TDBM', 'certificate_user': True}})
    return True


def is_system(u):
    """Accounts Authentik and infra-TAK run on, not people."""
    return (u.get('type') in ('service_account', 'internal_service_account')
            or bool(PROTECTED.match(u.get('username') or '')))


def summary(ak):
    """[{name, groups, admin, protected, active}] for every Authentik user that is a person."""
    out = []
    for u in ak.users():
        if is_system(u):
            continue
        names = ak.group_names(u)
        out.append({'name': u.get('username'), 'display': u.get('name') or '',
                    'groups': sorted((n[len(PREFIX):] for n in names if n.startswith(PREFIX) and n != ADMIN_GROUP), key=str.lower),
                    'dirs': to_dirs(n[len(PREFIX):] for n in names if n.startswith(PREFIX) and n != ADMIN_GROUP),
                    'admin': ADMIN_GROUP in names, 'akAdmin': 'authentik Admins' in names,
                    'active': bool(u.get('is_active', True))})
    return out
