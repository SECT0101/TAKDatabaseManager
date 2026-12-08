# SPDX-License-Identifier: AGPL-3.0-or-later
"""TAK Server's database: how to reach it, and the safe ways TDBM changes it.

TAK Server keeps its connection in CoreConfig.xml:
    <repository ...><connection url="jdbc:postgresql://127.0.0.1:5432/cot" username="martiuser" password="..."/>
TDBM uses exactly that, so it always works on the database TAK Server itself uses.

Every change TDBM makes goes through Change (below):
  * it runs in one transaction: all of it happens, or none of it;
  * before a row is deleted or changed, a copy goes into the schema tdbm_undo in the same
    transaction, so Undo can put it back;
  * TDBM's backups leave tdbm_undo out, and TAK Server never looks at it.
"""
import glob
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET

import psycopg
from psycopg import sql

UNDO_SCHEMA = 'tdbm_undo'
GROUP_TABLES = ['cot_router', 'cot_router_chat', 'mission', 'resource', 'client_endpoint_event', 'data_feed',
                'device_profile', 'video_connections_v2', 'video_connections', 'tak_user', 'ci_trap']
_IDENT = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,62}$')


class DbError(Exception):
    pass


def ident(name):
    if not _IDENT.match(name or ''):
        raise DbError('Not a usable table or column name: %r' % name)
    return sql.Identifier(name)


class Database:
    def __init__(self, coreconfig='/tak/CoreConfig.xml', host_override='', port_override=''):
        self.coreconfig = coreconfig
        self.host_override = host_override
        self.port_override = port_override
        self._info_cache = (0, None)
        self.lock = threading.RLock()        # held while the live database is swapped

    # ---------------- where the database is ----------------

    def settings(self):
        """{'host', 'port', 'dbname', 'user', 'password', 'url'} from CoreConfig.xml."""
        try:
            root = ET.parse(self.coreconfig).getroot()
        except (OSError, ET.ParseError) as e:
            raise DbError('Cannot read CoreConfig.xml: %s' % e)
        conn = None
        for el in root.iter():
            if el.tag.rsplit('}', 1)[-1] == 'connection' and (el.get('url') or '').startswith('jdbc:postgresql:'):
                conn = el
                break
        if conn is None:
            raise DbError('CoreConfig.xml has no <connection url="jdbc:postgresql:..."> in <repository>.')
        url = conn.get('url')
        m = re.match(r'^jdbc:postgresql://([^/:?]+|\[[^\]]+\])(?::(\d+))?/([^?]+)', url)
        if not m:
            raise DbError('Cannot read the database address in CoreConfig.xml: %s' % url)
        host = m.group(1).strip('[]')
        return {'host': self.host_override or host, 'port': int(self.port_override or m.group(2) or 5432),
                'dbname': m.group(3), 'user': conn.get('username') or 'martiuser',
                'password': conn.get('password') or '', 'url': url}

    def connect(self, dbname=None, autocommit=False, timeout=10):
        s = self.settings()
        try:
            return psycopg.connect(host=s['host'], port=s['port'], dbname=dbname or s['dbname'], user=s['user'],
                                   password=s['password'], connect_timeout=timeout, autocommit=autocommit,
                                   application_name='TDBM')
        except psycopg.OperationalError as e:
            raise DbError(friendly(e))

    @property
    def dbname(self):
        return self.settings()['dbname']

    def query(self, q, params=None, dbname=None, timeout_s=60):
        """Rows as dicts, read only."""
        with self.connect(dbname) as c:
            c.read_only = True
            with c.cursor(row_factory=psycopg.rows.dict_row) as x:
                x.execute('SET LOCAL statement_timeout = %d' % (timeout_s * 1000))
                x.execute(q, params)
                return x.fetchall() if x.description else []

    def one(self, q, params=None, dbname=None, timeout_s=60):
        rows = self.query(q, params, dbname, timeout_s)
        return rows[0] if rows else None

    def env(self):
        """Environment for pg_dump / pg_restore / psql."""
        s = self.settings()
        e = dict(os.environ)
        e.update({'PGHOST': s['host'], 'PGPORT': str(s['port']), 'PGUSER': s['user'], 'PGPASSWORD': s['password'],
                  'PGAPPNAME': 'TDBM', 'PGCONNECT_TIMEOUT': '15'})
        return e

    # ---------------- what the server is ----------------

    def info(self, fresh=False):
        t, cached = self._info_cache
        if cached and not fresh and time.time() - t < 30:
            return cached
        s = self.settings()
        out = {'host': s['host'], 'port': s['port'], 'dbname': s['dbname'], 'user': s['user'], 'ok': False}
        try:
            r = self.one("""SELECT current_setting('server_version_num')::int AS vnum, current_setting('server_version') AS version,
                   r.rolsuper AS superuser, r.rolcreatedb AS createdb, pg_database_size(current_database()) AS size,
                   current_setting('max_connections')::int AS max_conn,
                   (SELECT count(*) FROM pg_stat_activity) AS conns,
                   (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND application_name <> 'TDBM') AS tak_conns,
                   (SELECT extversion FROM pg_extension WHERE extname = 'postgis') AS postgis,
                   pg_get_userbyid(d.datdba) AS owner
                FROM pg_roles r, pg_database d WHERE r.rolname = current_user AND d.datname = current_database()""")
            out.update(r)
            out['major'] = r['vnum'] // 10000
            out['schema'] = self.schema_version()
            out['ok'] = True
        except (DbError, psycopg.Error) as e:
            out['error'] = friendly(e)
        self._info_cache = (time.time(), out)
        return out

    def schema_version(self):
        for t in ('schema_version', 'flyway_schema_history'):
            try:
                r = self.one("SELECT version FROM %s WHERE success AND version IS NOT NULL ORDER BY installed_rank DESC LIMIT 1" % t)
                if r:
                    return r['version']
            except psycopg.Error:
                continue
        return None

    def can_swap(self):
        i = self.info()
        return bool(i.get('ok') and (i.get('superuser') or (i.get('createdb') and i.get('owner') == i.get('user'))))

    def tool(self, name):
        """pg_dump / pg_restore / psql that fits the server: the server's own major version, or a newer one."""
        major = (self.info().get('major') or 0)
        found = {}
        for p in glob.glob('/usr/lib/postgresql/*/bin/' + name):
            try:
                found[int(p.split('/')[4])] = p
            except ValueError:
                pass
        if not found:
            raise DbError('%s is not installed in the TDBM container.' % name)
        if major in found:
            return found[major]
        newer = sorted(v for v in found if v >= major)
        if newer:
            return found[newer[0]]
        raise DbError('The database is PostgreSQL %d, newer than the %s in TDBM (%s). Update TDBM.'
                      % (major, name, ', '.join(map(str, sorted(found)))))

    # ---------------- tables ----------------

    def tables(self):
        return self.query("""SELECT c.relname AS name, c.reltuples::bigint AS est_rows,
                pg_total_relation_size(c.oid) AS total, pg_relation_size(c.oid) AS heap,
                GREATEST(COALESCE(s.n_live_tup, 0), c.reltuples::bigint, 0) AS live, COALESCE(s.n_dead_tup, 0) AS dead,
                s.last_vacuum, s.last_autovacuum, s.last_analyze, s.last_autoanalyze
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
            WHERE n.nspname = 'public' AND c.relkind = 'r' ORDER BY pg_total_relation_size(c.oid) DESC""")

    def has_table(self, name):
        return bool(self.one("SELECT 1 AS x FROM information_schema.tables WHERE table_schema = 'public' AND table_name = %s", (name,)))

    def columns(self, table):
        return [r['column_name'] for r in self.query(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = %s "
            "ORDER BY ordinal_position", (table,))]

    def exact_counts(self, dbname=None, tables=None):
        out = {}
        with self.connect(dbname) as c:
            c.read_only = True
            names = tables or [r[0] for r in c.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE'").fetchall()]
            for n in names:
                if n == 'spatial_ref_sys':
                    continue
                try:
                    out[n] = c.execute(sql.SQL('SELECT count(*) FROM public.{}').format(ident(n))).fetchone()[0]
                except psycopg.Error:
                    c.rollback()
                    c.read_only = True
        return out

    # ---------------- groups (TAK Server's channels) ----------------

    def groups(self):
        if not self.has_table('groups'):
            return []
        return self.query("SELECT id, name, bitpos, create_ts, type FROM groups ORDER BY lower(name)")


# A row's groups are a bit string; group N is the bit N places from the RIGHT end (TAK's RemoteUtil).
def has_bit_sql(col, bitpos_param):
    return sql.SQL("(length({c}) > {b} AND get_bit({c}, length({c}) - 1 - {b}) = 1)").format(
        c=sql.Identifier(col), b=bitpos_param)


ALL_GROUPS = 1024     # a vector with this many bits set means "every group" (TAK's own system missions use 4096 ones)
SYSTEM_MISSIONS = ('exchecktemplates', 'citrap')


def bits_of(vector, everyone=False):
    """Set of bit positions in a group vector string ('0101...'). A vector that has (nearly) every
    bit set stands for "all groups" and gives an empty set, unless everyone=True."""
    if not vector:
        return set()
    v = str(vector)
    if not everyone and v.count('1') >= ALL_GROUPS:
        return set()
    n = len(v)
    return {n - 1 - i for i, ch in enumerate(v) if ch == '1'}


def is_everyone(vector):
    return bool(vector) and str(vector).count('1') >= ALL_GROUPS


def friendly(e):
    if isinstance(e, DbError):
        return str(e)
    msg = str(e).strip().split('\n')[0]
    if 'password authentication failed' in msg:
        return 'The database refused the user name or password in CoreConfig.xml (%s).' % msg
    if 'Connection refused' in msg or 'could not connect' in msg or 'timeout expired' in msg:
        return 'The database is not answering (%s).' % msg
    if 'does not exist' in msg and 'database' in msg:
        return 'The database named in CoreConfig.xml does not exist (%s).' % msg
    return msg


# ---------------- changes with undo ----------------

class Change:
    """One change to TAK Server's database, with an undo copy.

        with Change(db, changes, 'Delete CoT older than 90 days', user) as ch:
            ch.delete('cot_image', 'cot_id IN (SELECT id FROM cot_router WHERE servertime < %s)', [cut])
            ch.delete('cot_router', 'servertime < %s', [cut])
        ch.summary -> {'cot_image': 0, 'cot_router': 14212}

    Deletes: the rows are copied to tdbm_undo.<change>_<n>, then deleted. Undo inserts them back.
    Updates: the key columns plus the old values of the changed columns are copied first. Undo
    writes the old values back.
    """

    def __init__(self, db, store, title, user, kind='cleanup', dry_run=False, keep_undo=True):
        self.db, self.store, self.title, self.user, self.kind = db, store, title, user, kind
        self.id = time.strftime('c%Y%m%d%H%M%S') + '%04d' % (int(time.time() * 1000) % 10000)
        self.steps = []
        self.summary = {}
        self.dry_run = dry_run
        self.keep_undo = keep_undo      # False only for very big cleanups, after a fresh tested backup
        self.conn = None
        self.notes = []
        self.extra = {}

    def __enter__(self):
        self.conn = self.db.connect()
        self.cur = self.conn.cursor()
        self.cur.execute("SET LOCAL statement_timeout = '3h'")
        self.cur.execute("SET LOCAL lock_timeout = '20s'")
        if not self.dry_run:
            self.cur.execute(sql.SQL('CREATE SCHEMA IF NOT EXISTS {}').format(sql.Identifier(UNDO_SCHEMA)))
        return self

    def _undo_name(self):
        return '%s_%d' % (self.id, len(self.steps))

    def count(self, table, where, params=()):
        q = sql.SQL('SELECT count(*) FROM public.{} WHERE ').format(ident(table)) + sql.SQL(where)
        self.cur.execute(q, params)
        return self.cur.fetchone()[0]

    def pk(self, table):
        self.cur.execute("""SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
            WHERE i.indrelid = ('public.' || quote_ident(%s))::regclass AND i.indisprimary ORDER BY a.attnum""", (table,))
        return [r[0] for r in self.cur.fetchall()]

    def delete(self, table, where, params=()):
        if not self.db_has(table):
            return 0
        if self.dry_run:
            n = self.count(table, where, params)
            self.summary[table] = self.summary.get(table, 0) + n
            return n
        if not self.keep_undo:
            self.cur.execute(sql.SQL('DELETE FROM public.{} WHERE ').format(ident(table)) + sql.SQL(where), params)
            n = self.cur.rowcount
            self.steps.append({'op': 'delete', 'table': table, 'undo': None, 'rows': n})
            self.summary[table] = self.summary.get(table, 0) + n
            return n
        u = self._undo_name()
        self.cur.execute(sql.SQL('CREATE TABLE {}.{} AS SELECT * FROM public.{} WHERE ').format(
            sql.Identifier(UNDO_SCHEMA), sql.Identifier(u), ident(table)) + sql.SQL(where), params)
        n = self.cur.rowcount
        self.cur.execute(sql.SQL('DELETE FROM public.{} WHERE ').format(ident(table)) + sql.SQL(where), params)
        if self.cur.rowcount != n:
            raise DbError('%s changed while TDBM was working on it (%d copied, %d deleted). Nothing was changed; try again.'
                          % (table, n, self.cur.rowcount))
        self.steps.append({'op': 'delete', 'table': table, 'undo': u, 'rows': n})
        self.summary[table] = self.summary.get(table, 0) + n
        return n

    def copy(self, table, where, params=()):
        """Keeps an undo copy of rows something else (TAK Server's API) is about to delete."""
        if not self.db_has(table):
            return 0
        if self.dry_run:
            n = self.count(table, where, params)
            self.summary[table] = self.summary.get(table, 0) + n
            return n
        u = self._undo_name()
        self.cur.execute(sql.SQL('CREATE TABLE {}.{} AS SELECT * FROM public.{} WHERE ').format(
            sql.Identifier(UNDO_SCHEMA), sql.Identifier(u), ident(table)) + sql.SQL(where), params)
        n = self.cur.rowcount
        self.steps.append({'op': 'delete', 'table': table, 'undo': u, 'rows': n, 'via': 'api'})
        self.summary[table] = self.summary.get(table, 0) + n
        return n

    def update(self, table, set_sql, where, params=(), set_params=(), cols=()):
        """UPDATE public.<table> SET <set_sql> WHERE <where>. `cols` = the columns set_sql changes."""
        if not self.db_has(table):
            return 0
        if self.dry_run:
            n = self.count(table, where, params)
            self.summary[table] = self.summary.get(table, 0) + n
            return n
        keys = self.pk(table)
        if not keys:
            raise DbError('%s has no primary key; TDBM cannot keep an undo copy of a change to it.' % table)
        u = self._undo_name()
        keep = sql.SQL(', ').join(ident(c) for c in list(keys) + [c for c in cols if c not in keys])
        self.cur.execute(sql.SQL('CREATE TABLE {}.{} AS SELECT {} FROM public.{} WHERE ').format(
            sql.Identifier(UNDO_SCHEMA), sql.Identifier(u), keep, ident(table)) + sql.SQL(where), params)
        n = self.cur.rowcount
        self.cur.execute(sql.SQL('UPDATE public.{} SET ').format(ident(table)) + sql.SQL(set_sql) + sql.SQL(' WHERE ')
                         + sql.SQL(where), list(set_params) + list(params))
        self.steps.append({'op': 'update', 'table': table, 'undo': u, 'rows': n, 'keys': keys, 'cols': list(cols)})
        self.summary[table] = self.summary.get(table, 0) + n
        return n

    def insert(self, table, row):
        """Adds one row; Undo deletes it again (by its primary key)."""
        if self.dry_run:
            self.summary[table] = self.summary.get(table, 0) + 1
            return None
        names = list(row)
        self.cur.execute(sql.SQL('INSERT INTO public.{} ({}) VALUES ({}) RETURNING *').format(
            ident(table), sql.SQL(', ').join(ident(c) for c in names), sql.SQL(', ').join(sql.Placeholder() * len(names))),
            [row[c] for c in names])
        cols = [d.name for d in self.cur.description]
        got = dict(zip(cols, self.cur.fetchone()))
        keys = self.pk(table)
        self.steps.append({'op': 'insert', 'table': table, 'rows': 1, 'keys': keys,
                           'key': {k: _jsonable(got[k]) for k in keys}})
        self.summary[table] = self.summary.get(table, 0) + 1
        return got

    def db_has(self, table):
        self.cur.execute("SELECT to_regclass('public.' || quote_ident(%s)) IS NOT NULL", (table,))
        return self.cur.fetchone()[0]

    def __exit__(self, et, ev, tb):
        try:
            if et is not None or self.dry_run:
                self.conn.rollback()
                return False
            self.conn.commit()
            if self.steps or self.extra.get('directory'):
                self.store.add_change({'id': self.id, 'title': self.title, 'user': self.user, 'kind': self.kind,
                                       'time': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                                       'steps': self.steps, 'summary': self.summary, 'notes': self.notes,
                                       'extra': self.extra, 'state': 'done' if self.keep_undo else 'no undo'})
        finally:
            self.conn.close()
        return False


def _jsonable(v):
    if isinstance(v, (int, float, str)) or v is None:
        return v
    return str(v)


def undo(db, change):
    """Puts back what a Change did. Raises DbError if it cannot be done cleanly (nothing is changed then)."""
    with db.connect() as c:
        x = c.cursor()
        x.execute("SET LOCAL statement_timeout = '30min'")
        restored = {}
        for st in reversed(change.get('steps') or []):
            t = st['table']
            if st['op'] == 'delete':
                u = sql.Identifier(UNDO_SCHEMA, st['undo'])
                x.execute("SELECT to_regclass(%s)", ('%s.%s' % (UNDO_SCHEMA, st['undo']),))
                if x.fetchone()[0] is None:
                    raise DbError('The undo copy of %s is gone (kept for a limited time).' % t)
                x.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s "
                          "ORDER BY ordinal_position", (UNDO_SCHEMA, st['undo']))
                cols = sql.SQL(', ').join(ident(r[0]) for r in x.fetchall())
                x.execute(sql.SQL('INSERT INTO public.{} ({}) SELECT {} FROM {} ON CONFLICT DO NOTHING').format(
                    ident(t), cols, cols, u))
                restored[t] = restored.get(t, 0) + x.rowcount
            elif st['op'] == 'update':
                u = sql.Identifier(UNDO_SCHEMA, st['undo'])
                sets = sql.SQL(', ').join(sql.SQL('{} = u.{}').format(ident(cn), ident(cn)) for cn in st['cols'])
                on = sql.SQL(' AND ').join(sql.SQL('t.{} = u.{}').format(ident(k), ident(k)) for k in st['keys'])
                x.execute(sql.SQL('UPDATE public.{} t SET {} FROM {} u WHERE {}').format(ident(t), sets, u, on))
                restored[t] = restored.get(t, 0) + x.rowcount
            elif st['op'] == 'insert':
                on = sql.SQL(' AND ').join(sql.SQL('{} = {}').format(ident(k), sql.Literal(v)) for k, v in st['key'].items())
                x.execute(sql.SQL('DELETE FROM public.{} WHERE ').format(ident(t)) + on)
                restored[t] = restored.get(t, 0) + x.rowcount
        c.commit()
    drop_undo(db, change)
    return restored


def drop_undo(db, change):
    with db.connect(autocommit=True) as c:
        for st in change.get('steps') or []:
            if st.get('undo'):
                c.execute(sql.SQL('DROP TABLE IF EXISTS {}').format(sql.Identifier(UNDO_SCHEMA, st['undo'])))


def undo_size(db):
    try:
        r = db.one("""SELECT COALESCE(sum(pg_total_relation_size(c.oid)), 0) AS size, count(*) AS n
                      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relkind = 'r'""",
                   (UNDO_SCHEMA,))
        return int(r['size']), int(r['n'])
    except (DbError, psycopg.Error):
        return 0, 0


def jdump(o):
    return json.dumps(o, default=str)
