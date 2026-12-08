# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read-only views of TAK Server's database: dashboard, CoT, Data Syncs (missions), data packages,
devices, groups. Nothing here changes anything."""
import time

import psycopg

from .db import GROUP_TABLES, SYSTEM_MISSIONS, DbError, bits_of, is_everyone, undo_size


def _pl(n, one, many):
    """"1 query", "2 queries"."""
    return '%s %s' % ('{:,}'.format(n), one if n == 1 else many)

TIME_COL = {'cot_router': 'servertime', 'cot_router_chat': 'servertime', 'client_endpoint_event': 'created_ts',
            'mission': 'create_time', 'resource': 'submissiontime'}


def _safe(fn, default=None):
    try:
        return fn()
    except (DbError, psycopg.Error):
        return default


class Inventory:
    def __init__(self, db, store, tak, backups, directory):
        self.db, self.store, self.tak, self.backups, self.dir = db, store, tak, backups, directory

    # ---------------- dashboard ----------------

    def dashboard(self):
        info = self.db.info(fresh=True)
        out = {'db': info, 'tables': [], 'warnings': [], 'counts': {}}
        disk = self.backups.disk()
        out['disk'] = disk
        out['dbDisk'] = self.backups.db_disk()
        last = self.backups.last_good()
        out['lastBackup'] = last and {'id': last['id'], 'created': last.get('created'), 'verified': last.get('verified'),
                                      'label': last.get('label'), 'kind': last.get('kind')}
        out['backups'] = len(self.backups.list())
        out['retention'] = self.tak.retention()
        out['tak'] = {'up': self.tak.up(), 'version': self.tak.version(), 'api': self.tak.can_api,
                      'control': self.tak.ctl_enabled, 'auth': self.tak.auth_mode()}
        out['undo'] = dict(zip(('size', 'tables'), undo_size(self.db))) if info.get('ok') else {'size': 0, 'tables': 0}
        out['restore'] = self.store.cache('restore')
        w = out['warnings']
        if not info.get('ok'):
            w.append({'level': 'bad', 'text': 'TDBM cannot reach the database: ' + (info.get('error') or ''), 'go': 'fixit'})
            return out
        tables = self.db.tables()
        out['tables'] = tables[:14]
        est = {t['name']: int(t['live']) for t in tables}
        keys = [k for k in ('cot_router', 'cot_router_chat', 'mission', 'resource', 'client_endpoint', 'client_endpoint_event',
                            'groups', 'certificate', 'error_logs', 'mission_subscription') if k in est]
        small = [k for k in keys if est[k] < 1000000]      # exact for small tables; statistics can lag after a restore
        exact = _safe(lambda: self.db.exact_counts(tables=small), {}) or {}
        est.update(exact)
        out['counts'] = {k: est.get(k, 0) for k in ('cot_router', 'cot_router_chat', 'mission', 'resource', 'client_endpoint',
                                                    'client_endpoint_event', 'groups', 'certificate', 'error_logs', 'mission_subscription')}
        cot = _safe(lambda: self.db.one("SELECT min(servertime) AS oldest, max(servertime) AS newest FROM cot_router"), {}) or {}
        out['cot'] = cot
        out['devices'] = _safe(lambda: self.db.one("""SELECT
                count(*) FILTER (WHERE last > now() - interval '1 day') AS day,
                count(*) FILTER (WHERE last > now() - interval '7 days') AS week, count(*) AS total
            FROM (SELECT client_endpoint_id, max(created_ts) AS last FROM client_endpoint_event GROUP BY 1) s"""), {}) or {}
        out['certs'] = _safe(lambda: self.db.one("""SELECT
                count(*) FILTER (WHERE expiration_date < now()) AS expired,
                count(*) FILTER (WHERE expiration_date BETWEEN now() AND now() + interval '30 days') AS soon,
                count(*) FILTER (WHERE revocation_date IS NOT NULL) AS revoked, count(*) AS total FROM certificate"""), {}) or {}
        out['files'] = _safe(lambda: self.db.one("SELECT count(*) AS n, COALESCE(sum(octet_length(data)), 0) AS size FROM resource"), {}) or {}
        out['activity'] = _safe(lambda: self.db.one("""SELECT
                (SELECT count(*) FROM pg_stat_activity WHERE state <> 'idle' AND now() - query_start > interval '5 minutes'
                    AND backend_type = 'client backend') AS slow,
                (SELECT count(*) FROM pg_locks WHERE NOT granted) AS waiting"""), {}) or {}
        # ---- warnings, worst first
        if disk['total'] and disk['free'] / disk['total'] < 0.10:
            w.append({'level': 'bad', 'text': 'Backup disk is %d%% full.' % (100 - 100 * disk['free'] / disk['total']), 'go': 'backups'})
        elif disk['total'] and disk['free'] / disk['total'] < 0.20:
            w.append({'level': 'warn', 'text': 'Backup disk is %d%% full.' % (100 - 100 * disk['free'] / disk['total']), 'go': 'backups'})
        dd = out['dbDisk']
        if dd and dd['total'] and dd['free'] / dd['total'] < 0.10:
            w.append({'level': 'bad', 'text': 'The database server\'s disk is %d%% full: PostgreSQL (and TAK Server) stops when it '
                                              'is full.' % (100 - 100 * dd['free'] / dd['total']), 'go': 'cleanup'})
        elif dd and dd['total'] and dd['free'] / dd['total'] < 0.20:
            w.append({'level': 'warn', 'text': 'The database server\'s disk is %d%% full.' % (100 - 100 * dd['free'] / dd['total']),
                      'go': 'cleanup'})
        if not last:
            w.append({'level': 'bad', 'text': 'There is no backup of this database yet.', 'go': 'backups'})
        else:
            age = time.time() - _ts(last.get('created'))
            if age > 7 * 86400:
                w.append({'level': 'warn', 'text': 'The newest backup is %s old.' % _pl(age // 86400, 'day', 'days'), 'go': 'backups'})
            if not (last.get('verified') or {}).get('ok'):
                w.append({'level': 'warn', 'text': 'The newest backup has not been checked with a test restore.', 'go': 'backups'})
        if not self.store.settings()['schedule']['enabled']:
            w.append({'level': 'warn', 'text': 'Scheduled backups are off.', 'go': 'backups'})
        ret = out['retention']
        if ret.get('found') and ret['map'].get('cot') is None:
            w.append({'level': 'warn', 'text': 'TAK Server has no CoT retention policy: old position reports are kept forever '
                                               '(set one in TAK Server Web Admin > Data Retention, or use Cleanup).', 'go': 'cleanup'})
        if info['conns'] > 0.8 * info['max_conn']:
            w.append({'level': 'bad', 'text': '%d of %d database connections are in use.' % (info['conns'], info['max_conn']), 'go': 'maintenance'})
        if out['activity'].get('slow'):
            w.append({'level': 'warn', 'text': '%s run for more than 5 minutes.' % _pl(out['activity']['slow'], 'query has', 'queries have'), 'go': 'maintenance'})
        if out['activity'].get('waiting'):
            w.append({'level': 'warn', 'text': '%s waiting for locks.' % _pl(out['activity']['waiting'], 'query is', 'queries are'), 'go': 'maintenance'})
        bloat = [t for t in tables if t['dead'] > 100000 and t['dead'] > 0.2 * max(1, t['live'])]
        if bloat:
            w.append({'level': 'warn', 'text': 'Tables with many dead rows (VACUUM helps): ' + ', '.join(t['name'] for t in bloat[:5]),
                      'go': 'maintenance'})
        if out['certs'].get('soon'):
            w.append({'level': 'info', 'text': '%s within 30 days.' % _pl(out['certs']['soon'], 'enrolled certificate expires', 'enrolled certificates expire'), 'go': 'cleanup'})
        if out['undo']['size'] > 2 * 1024 ** 3:
            w.append({'level': 'info', 'text': 'Undo copies use %.1f GB in the database.' % (out['undo']['size'] / 1024 ** 3), 'go': 'history'})
        if not info.get('postgis'):
            w.append({'level': 'bad', 'text': 'The PostGIS extension is missing; TAK Server needs it.', 'go': 'fixit'})
        if out['tak']['up'] is False:
            w.append({'level': 'bad', 'text': 'TAK Server is not answering on its admin port.', 'go': 'fixit'})
        if out['restore'] and out['restore'].get('old'):
            w.append({'level': 'info', 'text': 'A restore was done %s; the database from before is still kept (%s).'
                      % (out['restore'].get('time', ''), out['restore']['old']), 'go': 'backups'})
        return out

    # ---------------- CoT ----------------

    def cot_types(self, days=None):
        q = "SELECT cot_type, count(*) AS n, min(servertime) AS oldest, max(servertime) AS newest FROM cot_router"
        if days:
            q += " WHERE servertime > now() - make_interval(days => %d)" % int(days)
        return self.db.query(q + " GROUP BY cot_type ORDER BY n DESC LIMIT 60", timeout_s=600)

    def cot_by_month(self):
        return self.db.query("SELECT to_char(date_trunc('month', servertime), 'YYYY-MM') AS month, count(*) AS n "
                             "FROM cot_router GROUP BY 1 ORDER BY 1", timeout_s=600)

    def cot_uids(self, limit=200, days=30):
        """Busiest UIDs of the last `days` days (uses the servertime index, so it stays quick on big servers)."""
        return self.db.query("""SELECT uid, count(*) AS n, max(servertime) AS last,
                (array_agg(substring(detail from 'callsign="([^"]*)"') ORDER BY servertime DESC))[1] AS callsign
            FROM cot_router WHERE servertime > now() - make_interval(days => %s)
            GROUP BY uid ORDER BY n DESC LIMIT %s""", (days, limit), timeout_s=600)

    def cot_export(self, uid=None, callsign=None, start=None, end=None, types=None, limit=200000):
        where, p = ['true'], []
        if uid:
            where.append('uid = %s')
            p.append(uid)
        if callsign:
            where.append("detail LIKE %s")
            p.append('%%callsign="%s"%%' % callsign.replace('%', '').replace('_', r'\_'))
        if start:
            where.append('servertime >= %s')
            p.append(start)
        if end:
            where.append('servertime <= %s')
            p.append(end)
        if types:
            where.append('cot_type LIKE %s')
            p.append(types.replace('%', '') + '%')
        q = ("SELECT uid, cot_type, servertime, time, ST_Y(event_pt) AS lat, ST_X(event_pt) AS lon, point_hae AS hae, "
             "substring(detail from 'callsign=\"([^\"]*)\"') AS callsign FROM cot_router WHERE " + ' AND '.join(where) +
             " ORDER BY uid, servertime LIMIT %d" % int(limit))
        return self.db.query(q, p, timeout_s=900)

    # ---------------- missions ----------------

    def missions(self):
        if not self.db.has_table('mission'):
            return []
        rows = self.db.query("""SELECT m.id, m.name, m.creatoruid, m.create_time, m.last_edited, m.tool, m.description,
                m.expiration, m.invite_only, (m.password_hash IS NOT NULL AND m.password_hash <> '') AS password,
                m.groups::text AS groups, m.parent_mission_id,
                (SELECT count(*) FROM mission_subscription s WHERE s.mission_id = m.id) AS subscribers,
                (SELECT count(*) FROM mission_uid u WHERE u.mission_id = m.id) AS uids,
                (SELECT count(*) FROM mission_resource r WHERE r.mission_id = m.id) AS files,
                (SELECT max(ts) FROM mission_change c WHERE c.mission_id = m.id) AS last_change,
                (SELECT callsign FROM client_endpoint e WHERE e.uid = m.creatoruid LIMIT 1) AS creator_callsign
            FROM mission m ORDER BY lower(m.name)""")
        names = {g['bitpos']: g['name'] for g in self.db.groups()}
        for r in rows:
            g = r.pop('groups')
            r['groupNames'] = ['(all groups)'] if is_everyone(g) else sorted(names.get(b, '#%d' % b) for b in bits_of(g))
            r['system'] = r['name'] in SYSTEM_MISSIONS
            last = max([t for t in (r['last_edited'], r['last_change'], r['create_time']) if t] or [None]) if r['create_time'] else None
            r['lastActivity'] = last
        return rows

    def mission(self, mid):
        m = self.db.one("SELECT id, name, description, creatoruid, create_time, last_edited, tool, chatroom, expiration, "
                        "invite_only, guid::text AS guid FROM mission WHERE id = %s", (mid,))
        if not m:
            return None
        m['subscribers'] = self.db.query("""SELECT s.client_uid, s.username, s.create_time, r.role AS role_name,
                (SELECT callsign FROM client_endpoint e WHERE e.uid = s.client_uid LIMIT 1) AS callsign,
                (SELECT max(ev.created_ts) FROM client_endpoint e JOIN client_endpoint_event ev ON ev.client_endpoint_id = e.id
                   WHERE e.uid = s.client_uid) AS last_seen
            FROM mission_subscription s LEFT JOIN role r ON r.id = s.role_id WHERE s.mission_id = %s ORDER BY s.create_time""", (mid,))
        m['files'] = self.db.query("""SELECT r.id, r.name, r.filename, octet_length(r.data) AS size, r.submitter, r.submissiontime, r.hash
            FROM mission_resource mr JOIN resource r ON r.hash = mr.resource_hash WHERE mr.mission_id = %s
            ORDER BY r.submissiontime DESC""", (mid,))
        m['uids'] = self.db.query("""SELECT mu.uid, (SELECT max(servertime) FROM cot_router c WHERE c.uid = mu.uid) AS last
            FROM mission_uid mu WHERE mu.mission_id = %s""", (mid,))
        m['changes'] = self.db.query("SELECT ts, change_type, creatoruid, uid, hash FROM mission_change WHERE mission_id = %s "
                                     "ORDER BY ts DESC LIMIT 25", (mid,))
        m['keywords'] = [r['keyword'] for r in self.db.query("SELECT keyword FROM mission_keyword WHERE mission_id = %s", (mid,))]
        return m

    # ---------------- Data Sync files ----------------

    def files(self, q='', limit=2000):
        where, p = '', []
        if q:
            where = "WHERE r.name ILIKE %s OR r.filename ILIKE %s OR r.submitter ILIKE %s OR r.hash = %s"
            p = ['%' + q + '%'] * 3 + [q]
        rows = self.db.query("""SELECT r.id, r.name, r.filename, r.mimetype, octet_length(r.data) AS size, r.submitter, r.creatoruid,
                r.submissiontime, r.hash, r.tool, r.keywords, r.expiration, r.groups::text AS groups,
                (SELECT count(*) FROM resource d WHERE d.hash = r.hash) AS copies,
                (SELECT string_agg(m.name, ', ') FROM mission_resource mr JOIN mission m ON m.id = mr.mission_id
                   WHERE mr.resource_hash = r.hash) AS missions
            FROM resource r %s ORDER BY r.submissiontime DESC LIMIT %d""" % (where, int(limit)), p, timeout_s=300)
        names = {g['bitpos']: g['name'] for g in self.db.groups()}
        for r in rows:
            r['groupNames'] = sorted(names.get(b, '#%d' % b) for b in bits_of(r.pop('groups')))
        return rows

    def file_data(self, rid):
        return self.db.one("SELECT name, filename, mimetype, data FROM resource WHERE id = %s", (rid,))

    # ---------------- devices ----------------

    def devices(self):
        if not self.db.has_table('client_endpoint'):
            return []
        rows = self.db.query("""SELECT e.id, e.callsign, e.uid, e.username, e.team, e.role, s.last, s.first, s.events,
                (SELECT client_version FROM client_endpoint_event v WHERE v.client_endpoint_id = e.id ORDER BY created_ts DESC LIMIT 1) AS version,
                (SELECT groups::text FROM client_endpoint_event v WHERE v.client_endpoint_id = e.id ORDER BY created_ts DESC LIMIT 1) AS groups
            FROM client_endpoint e LEFT JOIN (SELECT client_endpoint_id, max(created_ts) AS last, min(created_ts) AS first, count(*) AS events
                FROM client_endpoint_event GROUP BY 1) s ON s.client_endpoint_id = e.id ORDER BY s.last DESC NULLS LAST""", timeout_s=300)
        names = {g['bitpos']: g['name'] for g in self.db.groups()}
        for r in rows:
            r['groupNames'] = sorted(names.get(b, '#%d' % b) for b in bits_of(r.pop('groups')))
        return rows

    # ---------------- users (directory + devices) ----------------

    def users(self):
        users = []
        try:
            users = self.dir.users()
        except Exception as e:      # directory down: still show devices
            users = []
            err = str(e)
        else:
            err = None
        devs = self.devices() if self.db.info().get('ok') else []
        byname = {}
        for d in devs:
            if d.get('username'):
                byname.setdefault(d['username'].lower(), []).append(d)
        seen = set()
        for u in users:
            ds = byname.get((u['name'] or '').lower(), [])
            seen.update(id(d) for d in ds)
            u['devices'] = [{'callsign': d['callsign'], 'uid': d['uid'], 'last': d['last'], 'version': d['version']} for d in ds]
            u['lastSeen'] = max([d['last'] for d in ds if d['last']] or [None]) if ds else None
        for d in devs:
            if id(d) not in seen:
                users.append({'name': d.get('username') or '', 'source': 'device', 'groups': d['groupNames'], 'admin': False,
                              'active': True, 'devices': [{'callsign': d['callsign'], 'uid': d['uid'], 'last': d['last'],
                                                           'version': d['version']}],
                              'lastSeen': d['last'], 'protected': False})
        return {'users': users, 'error': err}

    # ---------------- groups ----------------

    def group_usage(self, job=None):
        """One pass over every table with a groups column: rows and newest row per group bit."""
        usage = {}
        for t in GROUP_TABLES:
            if not self.db.has_table(t):
                continue
            tc = TIME_COL.get(t)
            if job:
                job.say('Scanning %s ...' % t)
            q = "SELECT groups::text AS g, count(*) AS n%s FROM %s WHERE groups IS NOT NULL GROUP BY groups" % (
                (', max(%s) AS last' % tc) if tc else '', t)
            try:
                rows = self.db.query(q, timeout_s=3600)
            except (DbError, psycopg.Error) as e:
                if job:
                    job.say('  skipped: %s' % e)
                continue
            for r in rows:
                for b in bits_of(r['g']):
                    u = usage.setdefault(str(b), {'rows': {}, 'last': None})
                    u['rows'][t] = u['rows'].get(t, 0) + r['n']
                    last = r.get('last')
                    if last and (u['last'] is None or str(last) > u['last']):
                        u['last'] = str(last)
        res = {'time': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'usage': usage}
        self.store.cache('groupscan', res)
        return res

    def groups(self):
        rows = self.db.groups() if self.db.info().get('ok') else []
        scan = self.store.cache('groupscan') or {}
        usage = scan.get('usage') or {}
        try:
            dg = self.dir.groups()
            derr = None
        except Exception as e:
            dg, derr = {}, str(e)
        prot = set(self.store.settings()['protected'])
        out = []
        seen = set()
        for g in rows:
            u = usage.get(str(g['bitpos'])) or {}
            d = dg.get(g['name']) or {}
            seen.add(g['name'])
            total = sum((u.get('rows') or {}).values())
            st = 'in use'
            if g['name'] in prot:
                st = 'protected'
            elif not d and scan and total:
                st = 'orphaned'          # data still carries it, but no user can get it any more
            elif not d and scan and not total:
                st = 'unused'
            elif not d:
                st = 'not in directory'
            out.append({'name': g['name'], 'id': g['id'], 'bitpos': g['bitpos'], 'created': g['create_ts'], 'inDb': True,
                        'rows': u.get('rows') or {}, 'total': total, 'last': u.get('last'), 'sources': d.get('sources', []),
                        'members': d.get('members', 0), 'status': st, 'scanned': bool(scan)})
        for name, d in dg.items():
            if name not in seen:
                out.append({'name': name, 'inDb': False, 'rows': {}, 'total': 0, 'sources': d.get('sources', []),
                            'members': d.get('members', 0), 'status': 'not used yet', 'scanned': bool(scan)})
        return {'groups': sorted(out, key=lambda x: x['name'].lower()), 'scan': scan.get('time'), 'directoryError': derr}


def _ts(iso):
    import calendar
    try:
        return calendar.timegm(time.strptime(iso, '%Y-%m-%dT%H:%M:%SZ'))
    except (TypeError, ValueError):
        return 0
