# SPDX-License-Identifier: AGPL-3.0-or-later
"""Maintenance (VACUUM, REINDEX, running queries), Fix-It checks and the SQL console."""
import re
import secrets
import threading
import time

import psycopg
from psycopg import sql

from .db import DbError, friendly, ident, undo_size

# ---------------- running queries ----------------



def _pl(n, one, many):
    """"1 query", "2 queries"."""
    return '%s %s' % ('{:,}'.format(n), one if n == 1 else many)

def activity(db):
    return db.query("""SELECT pid, usename AS user, application_name AS app, client_addr::text AS client, datname AS database,
            state, wait_event_type, wait_event, backend_type, query_start, xact_start,
            EXTRACT(epoch FROM now() - query_start)::int AS seconds, left(query, 500) AS query,
            pid = pg_backend_pid() AS self
        FROM pg_stat_activity WHERE backend_type = 'client backend' ORDER BY state = 'idle', query_start NULLS LAST""")


def locks(db):
    return db.query("""SELECT w.pid AS waiting_pid, left(w.query, 200) AS waiting_query, b.pid AS blocking_pid,
            left(b.query, 200) AS blocking_query, b.application_name AS blocking_app
        FROM pg_stat_activity w JOIN LATERAL unnest(pg_blocking_pids(w.pid)) bp(pid) ON true
        JOIN pg_stat_activity b ON b.pid = bp.pid""")


def signal(db, pid, how):
    fn = 'pg_cancel_backend' if how == 'cancel' else 'pg_terminate_backend'
    with db.connect(autocommit=True) as c:
        me = c.execute('SELECT pg_backend_pid()').fetchone()[0]
        row = c.execute('SELECT backend_type, application_name FROM pg_stat_activity WHERE pid = %s', (pid,)).fetchone()
        if not row:
            raise DbError('That query has already finished.')
        if pid == me or row[1] == 'TDBM':
            raise DbError('That is TDBM itself.')
        if row[0] != 'client backend':
            raise DbError('Only client connections can be stopped here.')
        return c.execute(sql.SQL('SELECT {}(%s)').format(sql.Identifier(fn)), (pid,)).fetchone()[0]


# ---------------- VACUUM / REINDEX ----------------


def vacuum(job, db, table=None, full=False, analyze=True):
    tables = [table] if table else [r['name'] for r in db.tables()]
    opts = []
    if full:
        opts.append('FULL')
    if analyze:
        opts.append('ANALYZE')
    with db.connect(autocommit=True) as c:
        c.execute("SET statement_timeout = 0")
        for i, t in enumerate(tables):
            if t == 'spatial_ref_sys':
                continue
            job.progress(i, len(tables), t)
            before = c.execute('SELECT pg_total_relation_size(%s::regclass)', ('public.' + t,)).fetchone()[0]
            t0 = time.time()
            q = sql.SQL('VACUUM ') + (sql.SQL('(%s) ' % ', '.join(opts)) if opts else sql.SQL('')) + sql.SQL('public.{}').format(ident(t))
            c.execute(q)
            after = c.execute('SELECT pg_total_relation_size(%s::regclass)', ('public.' + t,)).fetchone()[0]
            job.say('VACUUM %s %s: %d s%s' % (' '.join(opts), t, time.time() - t0,
                                              (', %s freed' % _h(before - after)) if before > after else ''))
    return {'tables': len(tables)}


def reindex(job, db, table):
    with db.connect(autocommit=True) as c:
        c.execute("SET statement_timeout = 0")
        job.say('REINDEX TABLE CONCURRENTLY %s ...' % table)
        t0 = time.time()
        c.execute(sql.SQL('REINDEX TABLE CONCURRENTLY public.{}').format(ident(table)))
        job.say('Done in %d s' % (time.time() - t0))


def invalid_indexes(db):
    return db.query("""SELECT c.relname AS index, t.relname AS table FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_class t ON t.oid = i.indrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace WHERE NOT i.indisvalid AND n.nspname = 'public'""")


# ---------------- Fix-It ----------------


def fixit(db, tak, inv, directory, store, backups):
    out = []

    def add(key, title, status, detail, fix=None, go=None):
        out.append({'key': key, 'title': title, 'status': status, 'detail': detail, 'fix': fix, 'go': go})

    try:
        s = db.settings()
        add('config', 'TAK Server database settings', 'ok', 'CoreConfig.xml points at %s:%s, database "%s", user "%s".'
            % (s['host'], s['port'], s['dbname'], s['user']))
    except DbError as e:
        add('config', 'TAK Server database settings', 'bad', str(e),
            'Check the <repository><connection url=... username=... password=...> line in /opt/tak/CoreConfig.xml.')
        return out
    info = db.info(fresh=True)
    if not info.get('ok'):
        err = info.get('error') or ''
        fix = 'Check that PostgreSQL is running (systemctl status postgresql, or docker ps for takserver-db).'
        if 'password' in err or 'refused the user' in err:
            fix = ('The password in CoreConfig.xml does not match the database user. Either set it back in CoreConfig.xml, '
                   'or set the database user to it: sudo -u postgres psql -c "ALTER ROLE %s PASSWORD \'<the CoreConfig password>\'" '
                   '(container TAK: docker exec -u postgres takserver-db psql ...), then restart TAK Server.' % s['user'])
        elif 'does not exist' in err:
            fix = 'The database is missing: restore it from a backup (Backups tab) or run TAK Server\'s database setup again.'
        add('connect', 'Connect to the database', 'bad', err, fix)
        return out
    add('connect', 'Connect to the database', 'ok', 'PostgreSQL %s, %s, %d of %d connections in use.'
        % (info['version'], _h(info['size']), info['conns'], info['max_conn']))
    add('postgis', 'PostGIS extension', 'ok' if info.get('postgis') else 'bad',
        'PostGIS %s is installed.' % info['postgis'] if info.get('postgis') else 'PostGIS is missing: TAK Server cannot store positions.',
        None if info.get('postgis') else 'As the PostgreSQL superuser: CREATE EXTENSION postgis; in the cot database.')
    add('rights', 'Database user rights', 'ok' if db.can_swap() else 'warn',
        'User %s may %s.' % (info['user'], 'create and rename databases (safe restores work)' if db.can_swap()
                             else 'NOT create or rename databases, so TDBM cannot restore'),
        None if db.can_swap() else 'TAK Server\'s own setup makes martiuser a superuser; a managed database may not allow it.')
    add('schema', 'TAK Server schema', 'ok' if info.get('schema') else 'info',
        'Schema version %s.' % info['schema'] if info.get('schema') else 'No schema history table found (older TAK or a hand-made database).')
    wrap = db.one("SELECT max(age(datfrozenxid)) AS age FROM pg_database")
    a = int(wrap['age'] or 0)
    add('wrap', 'Transaction ID age', 'bad' if a > 1500000000 else ('warn' if a > 1000000000 else 'ok'),
        'Oldest unfrozen transaction is %s transactions old (PostgreSQL stops at about 2,100,000,000).' % '{:,}'.format(a),
        'Run VACUUM (Maintenance tab) on all tables.' if a > 1000000000 else None, 'maintenance')
    conn_pct = info['conns'] / max(1, info['max_conn'])
    add('conns', 'Connections', 'bad' if conn_pct > .9 else ('warn' if conn_pct > .75 else 'ok'),
        '%d of %d connections in use (%d by TAK Server).' % (info['conns'], info['max_conn'], info.get('tak_conns') or 0),
        'Look for stuck clients on the Maintenance tab.' if conn_pct > .75 else None, 'maintenance')
    act = activity(db)
    slow = [r for r in act if r['state'] != 'idle' and (r['seconds'] or 0) > 300 and not r['self']]
    idle_tx = [r for r in act if r['state'] == 'idle in transaction' and (r['seconds'] or 0) > 600]
    add('slow', 'Long-running queries', 'warn' if slow or idle_tx else 'ok',
        '%s over 5 minutes, %s idle inside a transaction over 10 minutes.' % (_pl(len(slow), 'query', 'queries'), _pl(len(idle_tx), 'connection', 'connections')),
        'Cancel them on the Maintenance tab if they are stuck.' if slow or idle_tx else None, 'maintenance')
    bad_idx = invalid_indexes(db)
    add('indexes', 'Indexes', 'warn' if bad_idx else 'ok',
        ('Broken indexes: ' + ', '.join('%s (%s)' % (r['index'], r['table']) for r in bad_idx)) if bad_idx else 'All indexes are valid.',
        'REINDEX those tables on the Maintenance tab.' if bad_idx else None, 'maintenance')
    tables = db.tables()
    stale = [t for t in tables if t['dead'] > 50000 and t['dead'] > 0.2 * max(1, t['live'])]
    add('bloat', 'Dead rows (space VACUUM can reuse)', 'warn' if stale else 'ok',
        ', '.join('%s: %s dead' % (t['name'], '{:,}'.format(t['dead'])) for t in stale[:6]) if stale else 'No table has many dead rows.',
        'Run VACUUM on them (Maintenance tab).' if stale else None, 'maintenance')
    ret = tak.retention()
    if ret.get('found'):
        cot = ret['map'].get('cot')
        add('retention', 'CoT retention policy', 'ok' if cot else 'warn',
            ('TAK Server deletes CoT older than %s.' % _dur(cot)) if cot else 'No CoT retention: CoT history grows forever.',
            None if cot else 'Set one in TAK Server Web Admin (port 8443) > Data Retention, or clean up by hand on the Cleanup tab.', 'cleanup')
    else:
        add('retention', 'CoT retention policy', 'info', 'TDBM cannot see retention-policy.yml (normal on older TAK Server versions).')
    up = tak.up()
    add('tak', 'TAK Server', 'ok' if up else ('bad' if up is False else 'info'),
        ('TAK Server answers on its admin port%s.' % (' (' + tak.api_version() + ')' if tak.can_api else '')) if up else
        ('TAK Server does not answer on its admin port.' if up is False else 'Cannot tell whether TAK Server is up.'),
        None if up else 'Check it: journalctl -u takserver -n 200 (or docker logs takserver). Most start failures are '
                        'the database password, a full disk, or a CoreConfig.xml mistake.', 'maintenance')
    dd = backups.db_disk()
    if dd:
        p2 = 100 - 100 * dd['free'] / max(1, dd['total'])
        add('dbdisk', 'Disk (database server)', 'bad' if p2 > 90 else ('warn' if p2 > 80 else 'ok'),
            '%d%% used, %s free. A full test restore or restore needs about %s free.' % (p2, _h(dd['free']), _h(info['size'] * 1.2)),
            'Remove old database copies (Backups tab), clean up CoT, or run VACUUM FULL.' if p2 > 80 else None, 'cleanup')
    else:
        add('dbdisk', 'Disk (database server)', 'info', 'TDBM cannot see the database server\'s disk (it is on another server, '
            'or the installer could not find it). Watch its free space yourself: a restore needs about %s free.' % _h(info['size'] * 1.2))
    disk = backups.disk()
    pct = 100 - 100 * disk['free'] / max(1, disk['total'])
    add('disk', 'Disk (TDBM backups)', 'bad' if pct > 90 else ('warn' if pct > 80 else 'ok'),
        '%d%% used, %s free.' % (pct, _h(disk['free'])), 'Remove old backups or CoT history.' if pct > 80 else None, 'backups')
    # data problems
    scan = store.cache('groupscan')
    if scan:
        g = inv.groups()
        orphan = [x for x in g['groups'] if x['status'] == 'orphaned']
        add('orphans', 'Data on groups nobody has any more', 'warn' if orphan else 'ok',
            ('%s still tag data but are not in %s: %s. Usually a renamed group: its old data is invisible now.'
             % (_pl(len(orphan), 'group', 'groups'), 'Authentik' if directory.mode == 'authentik' else 'the user file',
                ', '.join('%s (%s rows)' % (o['name'], '{:,}'.format(o['total'])) for o in orphan[:6]))) if orphan
            else 'Every group that tags data exists in the directory.',
            'Merge each into the group that replaced it (Users & Groups > Groups > Merge).' if orphan else None, 'groups')
    else:
        add('orphans', 'Data on groups nobody has any more', 'info', 'Run "Scan group use" on the Users & Groups tab to check.', None, 'groups')
    try:
        nog = db.one("SELECT count(*) AS n FROM mission WHERE groups IS NULL OR position('1' in groups::text) = 0")
        add('mgroups', 'Data Syncs without a group', 'warn' if nog['n'] else 'ok',
            '%s no group, so only admins see %s.' % (_pl(nog['n'], 'Data Sync has', 'Data Syncs have'), 'it' if nog['n'] == 1 else 'them') if nog['n'] else 'Every Data Sync has at least one group.',
            'Check them on the Data Sync tab.' if nog['n'] else None, 'missions')
    except (DbError, psycopg.Error):
        pass
    try:
        ex = db.one("SELECT count(*) FILTER (WHERE expiration > 0 AND expiration < extract(epoch FROM now())) AS expired, "
                    "count(*) - count(DISTINCT hash) AS dups FROM resource")
        add('files', 'Data packages', 'warn' if ex['expired'] or ex['dups'] else 'ok',
            '%s still stored, %s.' % (_pl(ex['expired'], 'expired data package', 'expired data packages'), _pl(ex['dups'], 'duplicate copy', 'duplicate copies')),
            'Remove them on the Cleanup tab.' if ex['expired'] or ex['dups'] else None, 'cleanup')
    except (DbError, psycopg.Error):
        pass
    size, n = undo_size(db)
    add('undo', 'Undo copies', 'info' if size < 2 * 1024 ** 3 else 'warn', '%d undo tables, %s.' % (n, _h(size)),
        'Old undo copies are removed after %d days (Settings).' % store.settings()['undoDays'], 'history')
    last = backups.last_good()
    add('backup', 'Backups', 'ok' if last and (last.get('verified') or {}).get('ok') else 'warn',
        ('Newest backup %s%s.' % (last['created'], ', test-restored' if (last.get('verified') or {}).get('ok') else ', not test-restored yet'))
        if last else 'No backup yet.', None if last else 'Make one on the Backups tab.', 'backups')
    return out


def access_check(db, directory, inv, user, mission_name):
    """Why a user does or does not see a mission: their groups against the mission's groups."""
    users = [u for u in directory.users() if (u['name'] or '').lower() == (user or '').lower()]
    if not users:
        raise DbError('No user named %s in %s.' % (user, 'Authentik' if directory.mode == 'authentik' else 'the user file'))
    u = users[0]
    groups = set(u['groups'])
    names = {g['bitpos']: g['name'] for g in db.groups()}
    from .db import bits_of, is_everyone
    out = {'user': u['name'], 'source': u['source'], 'groups': sorted(groups), 'admin': u.get('admin'),
           'active': u.get('active', True), 'missions': []}
    for m in db.query("SELECT name, groups::text AS g, invite_only, (password_hash IS NOT NULL AND password_hash <> '') AS pw FROM mission"
                      + (" WHERE name = %s" if mission_name else "") + " ORDER BY lower(name)", (mission_name,) if mission_name else None):
        if is_everyone(m['g']):
            out['missions'].append({'name': m['name'], 'groups': ['(all groups)'], 'common': ['(all groups)'], 'visible': True,
                                    'inviteOnly': m['invite_only'], 'password': m['pw']})
            continue
        mg = {names.get(b, '#%d' % b) for b in bits_of(m['g'])}
        common = sorted(groups & mg)
        out['missions'].append({'name': m['name'], 'groups': sorted(mg), 'common': common, 'visible': bool(common) or bool(u.get('admin')),
                                'inviteOnly': m['invite_only'], 'password': m['pw']})
    return out


# ---------------- SQL console ----------------

BLOCK = re.compile(r'\b(DROP|TRUNCATE|ALTER|CREATE|GRANT|REVOKE|COPY|VACUUM|REINDEX|CLUSTER|LOCK|LISTEN|NOTIFY|CALL|'
                   r'pg_read_file|pg_read_binary_file|pg_ls_dir|pg_stat_file|lo_import|lo_export|lo_unlink|dblink\w*|'
                   r'pg_terminate_backend|pg_cancel_backend|pg_reload_conf|pg_rotate_logfile|set_config|pg_sleep|'
                   r'pg_advisory\w*|SET\s+ROLE|SET\s+SESSION|RESET)\b|\bDO\s+(\$|\'\'|LANGUAGE)', re.I)
# Functions that read server files, run a query given as text, or reach other servers. Checked on the
# whole statement, inside strings too: query_to_xml('...') would otherwise run anything.
DANGER = re.compile(r'\b(query_to_xml\w*|cursor_to_xml\w*|query_to_json|database_to_xml\w*|schema_to_xml\w*|'
                    r'pg_read_file|pg_read_binary_file|pg_ls_\w+|pg_stat_file|pg_file_\w+|lo_\w+|loread|lowrite|'
                    r'dblink\w*|postgres_fdw|pg_execute_server_program|pg_write_server_files|pg_read_server_files|'
                    r'pg_terminate_backend|pg_cancel_backend|pg_reload_conf|pg_rotate_logfile|pg_promote|'
                    r'pg_switch_wal|pg_create_\w+|pg_drop_replication_slot|pg_replication_origin_\w+|set_config|'
                    r'pg_sleep\w*|pg_advisory\w*|pg_notify|txid_current|pg_import_system_collations|'
                    r'pg_logical_\w+|certificate_private_key|setval|ts_stat|ts_rewrite|'
                    r'pg_backup_\w+|pg_stat_reset\w*|pg_log_\w+|pg_wal_replay_\w+|pg_copy_\w+_slot|pg_replication_slot_advance|'
                    r'pg_sync_replication_slots|pg_(?:restore|clear)_\w+_stats|'
                    # PostGIS functions that add, change or drop tables and columns
                    r'addgeometrycolumn|dropgeometrycolumn|dropgeometrytable|updategeometrysrid|populate_geometry_columns|'
                    r'postgis_extensions_upgrade|createtopology|droptopology|copytopology|addtopogeometrycolumn|'
                    r'droptopogeometrycolumn|totopogeom|'
                    # password hashes and server configuration
                    r'pg_authid|pg_shadow|pg_user_mappings?|pg_hba_file_rules|pg_ident_file_mappings|pg_file_settings|pg_config)\b', re.I)
# write statements may only change TAK Server's own tables (schema public), never the system catalogs
WRITE_TARGET = re.compile(r'\b(?:UPDATE|DELETE\s+FROM|INSERT\s+INTO)\s+(?:ONLY\s+)?((?:"[^"]+"|\w+)(?:\s*\.\s*(?:"[^"]+"|\w+))?)', re.I)
# What PostgreSQL reads as one piece: quoted text of every kind, quoted names and comments. They are found in one pass, in
# the order they come, so a quote inside one of them never hides what follows it.
# Written as PostgreSQL reads it: a letter, digit, $ or any character past ASCII before a quote is part of a name, only
# these six characters are spaces, and a string that goes on after a line break is one string (E'' rules hold for all of it).
LEX = re.compile(r"""(?P<name>"(?:[^"]|"")*")|(?P<comment>--[^\n\r]*|/\*.*?\*/)|"""
                 r"""(?<![A-Za-z0-9_$\x80-\U0010ffff])\$(?P<tag>(?:[A-Za-z_\x80-\U0010ffff][A-Za-z0-9_\x80-\U0010ffff]*)?)\$.*?\$(?P=tag)\$|"""
                 r"""(?<![A-Za-z0-9_$\x80-\U0010ffff])[eE]'(?:[^'\\]|''|\\.)*'(?:(?:[ \t\f\v]|--[^\n\r]*)*[\n\r](?:[ \t\n\r\f\v]|--[^\n\r]*[\n\r])*'(?:[^'\\]|''|\\.)*')*|"""
                 r"""'(?:[^']|'')*'""", re.S)
WRITE = re.compile(r'^\s*(WITH\b.*\b(UPDATE|DELETE|INSERT)\b|UPDATE|DELETE|INSERT)\b', re.I | re.S)

SAVED = [
    ('Devices last seen', """SELECT e.callsign, e.username, e.uid, max(v.created_ts) AS last_seen, count(*) AS events
FROM client_endpoint e JOIN client_endpoint_event v ON v.client_endpoint_id = e.id
GROUP BY 1, 2, 3 ORDER BY last_seen DESC"""),
    ('CoT rows per type (last 7 days)', """SELECT cot_type, count(*) FROM cot_router
WHERE servertime > now() - interval '7 days' GROUP BY 1 ORDER BY 2 DESC"""),
    ('Biggest data packages', """SELECT id, name, filename, pg_size_pretty(octet_length(data)::bigint) AS size, submitter, submissiontime
FROM resource ORDER BY octet_length(data) DESC LIMIT 50"""),
    ('Data Sync subscribers', """SELECT m.name AS data_sync, s.username, s.client_uid, s.create_time
FROM mission_subscription s JOIN mission m ON m.id = s.mission_id ORDER BY 1, 4"""),
    ('Groups and their bit positions', "SELECT name, bitpos, create_ts FROM groups ORDER BY bitpos"),
    ('Table sizes', """SELECT relname AS table, pg_size_pretty(pg_total_relation_size(relid)) AS size, n_live_tup AS rows, n_dead_tup AS dead
FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC"""),
    ('Enrollment certificates expiring in 30 days', """SELECT subject_dn, client_uid, expiration_date FROM certificate
WHERE expiration_date BETWEEN now() AND now() + interval '30 days' ORDER BY expiration_date"""),
    ('Last position of every UID', """SELECT DISTINCT ON (uid) uid, cot_type, servertime,
  substring(detail from 'callsign="([^"]*)"') AS callsign, ST_Y(event_pt) AS lat, ST_X(event_pt) AS lon
FROM cot_router ORDER BY uid, servertime DESC"""),
]


class Console:
    """Read queries run in a READ ONLY transaction that is rolled back. Expert write queries
    run in a transaction that stays open for 2 minutes: the admin sees how many rows changed and
    then commits or rolls back. Anything not committed is rolled back."""

    def __init__(self, db):
        self.db = db
        self.pending = {}
        self._lock = threading.Lock()
        threading.Thread(target=self._reaper, daemon=True).start()

    def _reaper(self):
        while True:
            time.sleep(5)
            with self._lock:
                for tok, p in list(self.pending.items()):
                    if p['expires'] < time.time():
                        try:
                            p['conn'].rollback()
                            p['conn'].close()
                        except Exception:
                            pass
                        del self.pending[tok]

    @staticmethod
    def check(text, write):
        t = (text or '').strip().rstrip(';').strip()
        if not t:
            raise DbError('Type a query.')
        if len(t) > 20000:
            raise DbError('That query is too long.')
        # `named` keeps the quoted names (to see which table a change is for), `stripped` does not
        named = LEX.sub(lambda m: m.group(0) if m.group('name') else ' ' if m.group('comment') else "''", t)
        stripped = LEX.sub(lambda m: '""' if m.group('name') else m.group(0), named)
        if re.search(r'\bU&["\']', t, re.I):
            raise DbError('Names and text written as U&"..." are not allowed in the console.')
        if re.search(r"/\*|\*/|\$\w*\$|\d[eE]''", stripped) or stripped.replace("''", '').count("'") or stripped.replace('""', '').count('"'):
            raise DbError('A quote or a comment in that query is not closed.')
        if ';' in stripped:
            raise DbError('One statement at a time.')
        d = DANGER.search(t)
        if d:
            raise DbError('"%s" is not allowed in the console: it reads protected data (files, keys, passwords) or changes '
                          'the server outside TDBM\'s safety checks.' % d.group(1))
        m = BLOCK.search(stripped)
        if m:
            raise DbError('"%s" is not allowed in the console. Use the Maintenance or Cleanup tabs, or psql on the server.' % (m.group(1) or 'DO'))
        is_write = bool(WRITE.match(stripped))
        if is_write and re.match(r'^\s*(UPDATE|DELETE)\b', stripped, re.I) and not re.search(r'\bWHERE\b', stripped, re.I):
            raise DbError('An UPDATE or DELETE needs a WHERE clause (write WHERE true if you really mean every row).')
        if is_write and not write:
            raise DbError('That changes data. Turn on Expert mode to run it.')
        if is_write:
            for tgt in WRITE_TARGET.findall(named):
                parts = [p.strip().strip('"').lower() for p in tgt.split('.')]
                schema, table = (parts[0], parts[1]) if len(parts) == 2 else ('public', parts[0])
                if schema != 'public' or table.startswith('pg_') or table in ('spatial_ref_sys',):
                    raise DbError('Expert mode only changes TAK Server tables (schema public), not %s.' % tgt)
            if re.search(r'\bpg_catalog\b|\binformation_schema\b|\btdbm_undo\b', named, re.I):
                raise DbError('Expert mode does not touch system catalogs or TDBM\'s undo copies.')
        if not is_write and not re.match(r'^\s*(SELECT|WITH|EXPLAIN|SHOW|VALUES|TABLE)\b', stripped, re.I):
            raise DbError('Only SELECT / WITH / EXPLAIN / SHOW, or UPDATE / DELETE / INSERT in Expert mode.')
        if re.match(r'^\s*EXPLAIN\b.*\bANALY[SZ]E\b', stripped, re.I | re.S) and WRITE.search(stripped):
            raise DbError('EXPLAIN ANALYZE of a change would run it.')
        return t, is_write

    @staticmethod
    def _only_tak_tables(x, t):
        """Asks PostgreSQL itself which tables the statement changes (EXPLAIN plans it and runs nothing)."""
        x.execute('EXPLAIN (VERBOSE, FORMAT JSON) ' + t, prepare=True)
        todo = [p['Plan'] for p in x.fetchone()[0] if 'Plan' in p]
        while todo:
            n = todo.pop()
            todo += n.get('Plans') or []
            if n.get('Node Type') == 'ModifyTable':
                for r in [n] + (n.get('Target Tables') or []):
                    name = r.get('Relation Name')
                    if name and (r.get('Schema') != 'public' or name == 'spatial_ref_sys'):
                        raise DbError('Expert mode only changes TAK Server tables (schema public), not %s.' % name)

    def run(self, text, write, user, limit=1000):
        t, is_write = self.check(text, write)
        c = self.db.connect()
        try:
            x = c.cursor()
            if not is_write:
                c.read_only = True
            x.execute("SET LOCAL statement_timeout = '%ds'" % (120 if is_write else 60))
            x.execute("SET LOCAL lock_timeout = '5s'")
            t0 = time.time()
            if is_write:
                self._only_tak_tables(x, t)
            x.execute(t, prepare=True)      # a prepared statement is one statement: PostgreSQL itself refuses a second
            ms = int((time.time() - t0) * 1000)
            cols, rows, more = [], [], False
            if x.description:
                cols = [d.name for d in x.description]
                rows = x.fetchmany(limit + 1)
                more = len(rows) > limit
                rows = [[_cell(v) for v in r] for r in rows[:limit]]
            res = {'columns': cols, 'rows': rows, 'more': more, 'ms': ms, 'rowcount': x.rowcount, 'write': is_write}
            if is_write:
                tok = secrets.token_urlsafe(16)
                with self._lock:
                    self.pending[tok] = {'conn': c, 'user': user, 'expires': time.time() + 120, 'sql': t, 'rowcount': x.rowcount}
                res['token'] = tok
                res['expires'] = 120
                c = None
            return res
        except psycopg.Error as e:
            raise DbError(friendly(e))
        finally:
            if c is not None:
                c.rollback()
                c.close()

    def finish(self, tok, user, commit):
        with self._lock:
            p = self.pending.pop(tok, None)
        if not p:
            raise DbError('That change is no longer open (2 minutes passed, so it was rolled back).')
        if p['user'] != user:
            with self._lock:
                self.pending[tok] = p
            raise DbError('Only the admin who ran it can finish it.')
        try:
            if commit:
                p['conn'].commit()
            else:
                p['conn'].rollback()
        finally:
            p['conn'].close()
        return p


def _cell(v):
    if v is None or isinstance(v, (int, float, bool, str)):
        return v if not isinstance(v, str) or len(v) < 2000 else v[:2000] + '...'
    if isinstance(v, (bytes, bytearray, memoryview)):
        return '<%d bytes>' % len(bytes(v))
    s = str(v)
    return s if len(s) < 2000 else s[:2000] + '...'


def _h(n):
    n = float(n or 0)
    for u in ('B', 'KB', 'MB', 'GB', 'TB'):
        if abs(n) < 1024 or u == 'TB':
            return ('%d %s' % (n, u)) if u == 'B' else ('%.1f %s' % (n, u))
        n /= 1024


def _dur(sec):
    if not sec:
        return 'never'
    d = sec / 86400
    return '%g days' % round(d, 1) if d >= 1 else '%g hours' % round(sec / 3600, 1)
