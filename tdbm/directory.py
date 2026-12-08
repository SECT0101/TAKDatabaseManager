# SPDX-License-Identifier: AGPL-3.0-or-later
"""Where TAK Server's users and groups come from: Authentik (infra-TAK, LDAP) or TAK Server's
UserAuthenticationFile.xml. Both are changed only on request, each change is recorded with what
is needed to undo it, and the accounts infra-TAK runs on are never touched.
"""
import os
import re
import shutil
import time
import xml.etree.ElementTree as ET

from . import access
from .access import ADMIN_GROUP, PREFIX, PROTECTED, AccessError

_GROUP_RE = re.compile(r'^[^<>&"\x00-\x1f]{1,100}$')


class DirError(Exception):
    pass


class Directory:
    def __init__(self, mode, ak, uaf_path, backup_dir):
        self.mode = mode                  # authentik | file | off
        self.ak = ak
        self.uaf_path = uaf_path
        self.backup_dir = backup_dir

    @property
    def has_ak(self):
        return self.mode == 'authentik' and self.ak.available

    @property
    def has_uaf(self):
        return os.path.isfile(self.uaf_path)

    @property
    def uaf_writable(self):
        return self.has_uaf and os.access(self.uaf_path, os.W_OK)

    # ---------------- reading ----------------

    def users(self):
        """[{'name','source','groups','dirs','admin','active','lastLogin','protected','display'}]"""
        out = []
        if self.has_ak:
            for u in self.ak.users():
                names = self.ak.group_names(u)
                tak = [n[len(PREFIX):] for n in names if n.startswith(PREFIX) and n != ADMIN_GROUP]
                out.append({'name': u.get('username'), 'source': 'authentik', 'pk': u.get('pk'),
                            'display': u.get('name') or '', 'groups': sorted(tak, key=str.lower),
                            'dirs': access.to_dirs(tak), 'admin': ADMIN_GROUP in names,
                            'akAdmin': 'authentik Admins' in names, 'active': bool(u.get('is_active', True)),
                            'lastLogin': u.get('last_login'), 'protected': access.is_system(u),
                            'certOnly': bool((u.get('attributes') or {}).get('certificate_user'))})
        if self.has_uaf:
            for e in self.uaf_entries():
                out.append(dict(e, source='file'))
        return out

    def groups(self):
        """{name (without tak_): {'source': set, 'members': n, 'pk': ...}} from the directory."""
        out = {}
        if self.has_ak:
            for name, pk in self.ak.tak_groups().items():
                if name == ADMIN_GROUP:
                    continue
                out.setdefault(name[len(PREFIX):], {'sources': [], 'members': 0})['sources'].append('authentik')
                out[name[len(PREFIX):]]['pk'] = pk
            for u in self.users():
                if u['source'] != 'authentik':
                    continue
                for g in u['groups']:
                    if g in out:
                        out[g]['members'] += 1
        if self.has_uaf:
            for e in self.uaf_entries():
                for g in e['groups']:
                    d = out.setdefault(g, {'sources': [], 'members': 0})
                    if 'file' not in d['sources']:
                        d['sources'].append('file')
                    d['members'] += 1
        return out

    # ---------------- Authentik ----------------

    def _ak_user(self, name):
        if not self.has_ak:
            raise DirError('Authentik is not set up for TDBM on this server.')
        u = self.ak.user(name)
        if not u:
            raise DirError('No Authentik user named %s.' % name)
        if access.is_system(u) or PROTECTED.match(name or ''):
            raise DirError('%s is an account infra-TAK or Authentik runs on. TDBM does not change it.' % name)
        return u

    def ak_snapshot(self, name):
        """Everything needed to put the user back: name, display, active, attributes, groups."""
        u = self._ak_user(name)
        return {'username': u['username'], 'name': u.get('name') or '', 'email': u.get('email') or '',
                'is_active': bool(u.get('is_active', True)), 'path': u.get('path') or 'users',
                'attributes': u.get('attributes') or {}, 'groups': sorted(self.ak.group_names(u)), 'type': u.get('type')}

    def ak_set_active(self, name, active):
        u = self._ak_user(name)
        self.ak._call('PATCH', 'core/users/%s/' % u['pk'], {'is_active': bool(active)})

    def ak_delete(self, name):
        u = self._ak_user(name)
        snap = self.ak_snapshot(name)
        self.ak._call('DELETE', 'core/users/%s/' % u['pk'])
        return snap

    def ak_recreate(self, snap):
        """Undo of a delete: same user name, display name, attributes and groups (a new password is not set;
        certificate users do not have one)."""
        if self.ak.user(snap['username']):
            u = self.ak.user(snap['username'])
        else:
            body = {k: snap[k] for k in ('username', 'name', 'email', 'is_active', 'path', 'attributes') if k in snap}
            body['attributes'] = dict(body.get('attributes') or {}, restored_by='TDBM')
            u = self.ak._call('POST', 'core/users/', body)
        groups = self.ak_all_groups()
        for g in snap.get('groups') or []:
            if g in groups:
                try:
                    self.ak.add(groups[g], u['pk'])
                except AccessError:
                    pass

    def ak_all_groups(self):
        return {g['name']: g['pk'] for g in self.ak._all('core/groups/')}

    def ak_set_groups(self, name, tak_groups):
        """Sets the user's tak_ groups (names without tak_) and keeps every other group. Returns the old set."""
        u = self._ak_user(name)
        have = {n for n in self.ak.group_names(u) if n.startswith(PREFIX) and n != ADMIN_GROUP}
        want = {PREFIX + g for g in tak_groups if PREFIX + g != ADMIN_GROUP}   # TAK admin is never given from here
        groups = self.ak.tak_groups()
        missing = [g for g in want if g not in groups]
        if missing:
            raise DirError('No such group in Authentik: ' + ', '.join(m[len(PREFIX):] for m in missing))
        for g in want - have:
            self.ak.add(groups[g], u['pk'])
        for g in have - want:
            self.ak.remove(groups[g], u['pk'])
        return sorted(h[len(PREFIX):] for h in have)

    def ak_rename_group(self, old, new):
        if not _GROUP_RE.match(new or '') or new.startswith(PREFIX):
            raise DirError('Not a usable group name: %s (give it without the tak_ prefix).' % new)
        groups = self.ak.tak_groups()
        if PREFIX + old not in groups:
            raise DirError('No Authentik group tak_%s.' % old)
        if PREFIX + new in groups:
            raise DirError('tak_%s already exists in Authentik: use Merge instead.' % new)
        if PREFIX + old == ADMIN_GROUP:
            raise DirError('tak_ROLE_ADMIN cannot be renamed.')
        self.ak._call('PATCH', 'core/groups/%s/' % groups[PREFIX + old], {'name': PREFIX + new})

    def ak_members(self, group):
        return [u['name'] for u in self.users() if u['source'] == 'authentik' and group in u['groups']]

    def ak_move_members(self, src, dst):
        """Adds every member of tak_<src> to tak_<dst>. Returns the user names added."""
        groups = self.ak.tak_groups()
        if PREFIX + dst not in groups:
            raise DirError('No Authentik group tak_%s.' % dst)
        added = []
        for u in self.ak.users():
            names = self.ak.group_names(u)
            if PREFIX + src in names and PREFIX + dst not in names and not access.is_system(u):
                self.ak.add(groups[PREFIX + dst], u['pk'])
                added.append(u['username'])
        return added

    def ak_delete_group(self, name):
        groups = self.ak.tak_groups()
        if PREFIX + name not in groups:
            raise DirError('No Authentik group tak_%s.' % name)
        if PREFIX + name == ADMIN_GROUP:
            raise DirError('tak_ROLE_ADMIN cannot be removed.')
        members = self.ak_members(name)
        g = self.ak._call('GET', 'core/groups/%s/' % groups[PREFIX + name])
        self.ak._call('DELETE', 'core/groups/%s/' % groups[PREFIX + name])
        return {'name': PREFIX + name, 'members': members, 'attributes': g.get('attributes') or {}}

    def ak_create_group(self, full_name, attributes=None, members=()):
        g = self.ak._call('POST', 'core/groups/', {'name': full_name, 'is_superuser': False,
                                                    'attributes': dict(attributes or {}, created_by='TDBM')})
        for m in members:
            u = self.ak.user(m)
            if u:
                self.ak.add(g['pk'], u['pk'])
        return g

    # ---------------- UserAuthenticationFile.xml ----------------

    def _load(self):
        try:
            return ET.parse(self.uaf_path)
        except (OSError, ET.ParseError) as e:
            raise DirError('Cannot read UserAuthenticationFile.xml: %s' % e)

    @staticmethod
    def _tag(el):
        return el.tag.rsplit('}', 1)[-1]

    def uaf_entries(self):
        try:
            root = self._load().getroot()
        except DirError:
            return []
        out = []
        for u in root:
            if self._tag(u) != 'User':
                continue
            dirs = {}
            for g in u:
                t = self._tag(g)
                if t in ('groupList', 'groupListIN', 'groupListOUT') and g.text and g.text.strip():
                    dirs[g.text.strip()] = {'groupList': 'both', 'groupListIN': 'in', 'groupListOUT': 'out'}[t]
            name = u.get('identifier') or ''
            out.append({'name': name, 'fingerprint': (u.get('fingerprint') or '').upper(),
                        'groups': sorted(dirs, key=str.lower), 'dirs': dirs, 'admin': u.get('role') == 'ROLE_ADMIN',
                        'password': u.get('password') is not None, 'active': True,
                        'protected': bool(PROTECTED.match(name))})
        return out

    def _save(self, tree):
        if not self.uaf_writable:
            raise DirError('TDBM may not write UserAuthenticationFile.xml on this server.')
        root = tree.getroot()
        ns = root.tag[1:].split('}')[0] if root.tag.startswith('{') else ''
        os.makedirs(self.backup_dir, mode=0o700, exist_ok=True)
        stamp = time.strftime('%Y%m%d-%H%M%S') + '-%06d' % (int(time.time() * 1e6) % 1000000)
        shutil.copy2(self.uaf_path, os.path.join(self.backup_dir, 'UserAuthenticationFile.xml.%s' % stamp))
        olds = sorted(f for f in os.listdir(self.backup_dir) if f.startswith('UserAuthenticationFile.xml.'))
        for f in olds[:-30]:
            os.unlink(os.path.join(self.backup_dir, f))
        if ns:
            ET.register_namespace('', ns)
        ET.indent(tree, '    ')
        data = ET.tostring(root, encoding='UTF-8', xml_declaration=True)
        with open(self.uaf_path, 'r+b') as f:      # in place: bind-mounted, and TAK Server watches this file
            f.seek(0)
            f.write(data + b'\n')
            f.truncate()

    def uaf_remove(self, name):
        """Takes a user out of the file. Returns the entry as XML text (for undo)."""
        if PROTECTED.match(name or ''):
            raise DirError('%s is protected.' % name)
        tree = self._load()
        root = tree.getroot()
        hit = [u for u in root if self._tag(u) == 'User' and (u.get('identifier') or '') == name]
        if not hit:
            raise DirError('No user %s in UserAuthenticationFile.xml.' % name)
        xml = ET.tostring(hit[0], encoding='unicode')
        root.remove(hit[0])
        self._save(tree)
        return xml

    def uaf_add_back(self, xml):
        tree = self._load()
        root = tree.getroot()
        el = ET.fromstring(xml)
        name = el.get('identifier')
        if not any(self._tag(u) == 'User' and u.get('identifier') == name for u in root):
            root.append(el)
            self._save(tree)

    def uaf_set_groups(self, name, dirs):
        """dirs = {group: 'both'|'in'|'out'}. Returns the old dirs."""
        bad = [g for g in dirs if not _GROUP_RE.match(g)]
        if bad:
            raise DirError('Group names cannot hold < > & " or control characters: ' + ', '.join(bad))
        tree = self._load()
        root = tree.getroot()
        ns = root.tag[1:].split('}')[0] if root.tag.startswith('{') else ''
        q = (lambda t: '{%s}%s' % (ns, t)) if ns else (lambda t: t)
        u = next((u for u in root if self._tag(u) == 'User' and (u.get('identifier') or '') == name), None)
        if u is None:
            raise DirError('No user %s in UserAuthenticationFile.xml.' % name)
        tagdir = {'groupList': 'both', 'groupListIN': 'in', 'groupListOUT': 'out'}
        old = {}
        for g in [g for g in u if self._tag(g) in tagdir]:
            if g.text and g.text.strip():
                old[g.text.strip()] = tagdir[self._tag(g)]
            u.remove(g)
        for tag, d in (('groupList', 'both'), ('groupListIN', 'in'), ('groupListOUT', 'out')):
            for gname in sorted(dirs, key=str.lower):
                if dirs[gname] == d:
                    ET.SubElement(u, q(tag)).text = gname
        self._save(tree)
        return old

    def uaf_rename_group(self, old, new, merge=False):
        """Renames a group in every user's lists (merge=True: also when users already have `new`).
        Returns {user: old dirs} for undo."""
        if not _GROUP_RE.match(new or ''):
            raise DirError('Not a usable group name: %s' % new)
        tree = self._load()
        root = tree.getroot()
        before = {}
        for u in root:
            if self._tag(u) != 'User':
                continue
            els = [g for g in u if self._tag(g) in ('groupList', 'groupListIN', 'groupListOUT')]
            names = [g.text.strip() for g in els if g.text]
            if old not in names:
                continue
            before[u.get('identifier')] = {g.text.strip(): {'groupList': 'both', 'groupListIN': 'in', 'groupListOUT': 'out'}[self._tag(g)]
                                           for g in els if g.text}
            for g in els:
                if g.text and g.text.strip() == old:
                    if new in names:
                        u.remove(g)
                    else:
                        g.text = new
        if before:
            self._save(tree)
        return before

    def uaf_restore_groups(self, snapshot):
        """snapshot = {user: dirs}: puts these users' group lists back."""
        for name, dirs in snapshot.items():
            try:
                self.uaf_set_groups(name, dirs)
            except DirError:
                pass
