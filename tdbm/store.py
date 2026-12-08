# SPDX-License-Identifier: AGPL-3.0-or-later
"""TDBM's own files in /data (never in TAK Server's database):

    settings.json      schedule, retention, undo time, protected names
    state.json         maintenance mode
    changes.json       every change TDBM made, with its undo copy's name
    audit.log          who did what, one JSON line each
    backups/<id>/      cot.dump + meta.json + config/ (copies of TAK's config files)
    jobs/<id>.json     long jobs (backup, verify, restore, scans) and their log
"""
import json
import os
import re
import threading
import time

_lock = threading.RLock()

DEFAULTS = {
    'schedule': {'enabled': False, 'every': 'daily', 'weekday': 0, 'time': '02:30', 'verify': True},
    'retention': {'keep': 14, 'days': 30, 'keepManual': True},
    'undoDays': 14,
    'restartTak': True,                   # stop TAK Server during a restore (needs the TAK control helper)
    'protected': ['__ANON__', 'ROLE_ADMIN'],
    'maintenanceMinutes': 30,
    'staleDays': 90,
}


def now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def _read(path, default):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path, obj):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, indent=1, default=str)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


class Store:
    def __init__(self, root):
        self.root = root
        for d in ('backups', 'jobs', 'tmp', 'uploads', 'ctl'):
            os.makedirs(os.path.join(root, d), mode=0o700, exist_ok=True)

    def path(self, *p):
        return os.path.join(self.root, *p)

    # ---------------- settings ----------------

    def settings(self):
        s = json.loads(json.dumps(DEFAULTS))
        got = _read(self.path('settings.json'), {})
        for k, v in got.items():
            if isinstance(v, dict) and isinstance(s.get(k), dict):
                s[k].update(v)
            else:
                s[k] = v
        return s

    def save_settings(self, new):
        errs = []
        s = self.settings()
        sch = new.get('schedule') or {}
        if sch:
            if sch.get('every') not in ('daily', 'weekly'):
                errs.append('Backups run daily or weekly.')
            if not re.match(r'^([01]\d|2[0-3]):[0-5]\d$', sch.get('time') or ''):
                errs.append('Backup time is HH:MM (24-hour, server time UTC).')
            try:
                wd = int(sch.get('weekday', 0))
                assert 0 <= wd <= 6
            except (ValueError, TypeError, AssertionError):
                errs.append('Pick a day of the week.')
                wd = 0
            s['schedule'] = {'enabled': bool(sch.get('enabled')), 'every': sch.get('every'), 'weekday': wd,
                             'time': sch.get('time'), 'verify': bool(sch.get('verify'))}
        ret = new.get('retention') or {}
        if ret:
            try:
                keep, days = int(ret.get('keep')), int(ret.get('days'))
                if keep < 1 or keep > 500 or days < 1 or days > 3650:
                    raise ValueError
            except (ValueError, TypeError):
                errs.append('Keep 1-500 backups and 1-3650 days.')
                keep, days = s['retention']['keep'], s['retention']['days']
            s['retention'] = {'keep': keep, 'days': days, 'keepManual': bool(ret.get('keepManual'))}
        for k, lo, hi in (('undoDays', 1, 365), ('maintenanceMinutes', 5, 240), ('staleDays', 7, 3650)):
            if k in new:
                try:
                    v = int(new[k])
                    if not lo <= v <= hi:
                        raise ValueError
                    s[k] = v
                except (ValueError, TypeError):
                    errs.append('%s must be %d-%d.' % (k, lo, hi))
        if 'restartTak' in new:
            s['restartTak'] = bool(new['restartTak'])
        if 'protected' in new:
            names = [n.strip() for n in (new.get('protected') or []) if isinstance(n, str) and n.strip()]
            s['protected'] = sorted(set(names) | {'__ANON__'}, key=str.lower)
        if errs:
            raise ValueError(errs)
        with _lock:
            _write(self.path('settings.json'), s)
        return s

    # ---------------- maintenance mode ----------------

    def maintenance(self):
        st = _read(self.path('state.json'), {})
        m = st.get('maintenance') or {}
        if m.get('until', 0) > time.time():
            return {'on': True, 'until': m['until'], 'by': m.get('by'), 'left': int(m['until'] - time.time())}
        return {'on': False}

    def set_maintenance(self, on, user, minutes):
        with _lock:
            st = _read(self.path('state.json'), {})
            st['maintenance'] = {'until': time.time() + minutes * 60, 'by': user} if on else {}
            _write(self.path('state.json'), st)
        return self.maintenance()

    # ---------------- changes (undo) ----------------

    def changes(self):
        return _read(self.path('changes.json'), [])

    def add_change(self, ch):
        with _lock:
            cs = self.changes()
            cs.insert(0, ch)
            _write(self.path('changes.json'), cs[:1000])

    def update_change(self, cid, **kw):
        with _lock:
            cs = self.changes()
            for c in cs:
                if c['id'] == cid:
                    c.update(kw)
            _write(self.path('changes.json'), cs)

    def change(self, cid):
        return next((c for c in self.changes() if c['id'] == cid), None)

    # ---------------- audit ----------------

    def audit(self, user, action, detail=None, change=None):
        rec = {'time': now_iso(), 'user': user or '-', 'action': action}
        if detail:
            rec['detail'] = detail
        if change:
            rec['change'] = change
        with _lock:
            p = self.path('audit.log')
            try:
                if os.path.getsize(p) > 20 * 1024 * 1024:     # keep it bounded: one older file
                    os.replace(p, p + '.1')
            except OSError:
                pass
            with open(self.path('audit.log'), 'a', encoding='utf-8') as f:
                f.write(json.dumps(rec, default=str) + '\n')
            os.chmod(self.path('audit.log'), 0o600)

    def audit_lines(self, limit=2000, q=''):
        lines = []
        for name in ('audit.log.1', 'audit.log'):
            try:
                with open(self.path(name), encoding='utf-8') as f:
                    lines += f.readlines()
            except OSError:
                pass
        out = []
        for ln in reversed(lines):
            try:
                rec = json.loads(ln)
            except ValueError:
                continue
            if q and q.lower() not in ln.lower():
                continue
            out.append(rec)
            if len(out) >= limit:
                break
        return out

    # ---------------- cached scan results ----------------

    def cache(self, name, value=None):
        p = self.path('cache-%s.json' % name)
        if value is None:
            return _read(p, None)
        with _lock:
            _write(p, value)
        return value
