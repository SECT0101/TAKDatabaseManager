# SPDX-License-Identifier: AGPL-3.0-or-later
"""Backups of TAK Server's database: make, check, keep, download, upload, restore.

A backup is a folder /data/backups/<id>/ with
    cot.dump     pg_dump custom format of the whole database (TDBM's undo copies left out)
    meta.json    when, who, PostgreSQL/PostGIS/schema versions, row counts, check results
    config/      copies of CoreConfig.xml, UserAuthenticationFile.xml and the retention policy,
                 for your records (TDBM never writes them back)

Restoring never overwrites the live database in place. The backup goes into a NEW database
first; only when that worked is it swapped in by renaming (a few seconds), and the database from
before is kept under another name, so "Roll back" can swap it back.
"""
import calendar
import datetime
import json
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import time

import psycopg
from psycopg import sql

from .db import DbError, UNDO_SCHEMA
from .jobs import JobError
from .maint import LEX

ID_RE = re.compile(r'^b\d{8}-\d{6}(-[a-z0-9]{1,12})?$')
HARMLESS = [re.compile(p, re.I) for p in (
    r'must be owner of extension', r'extension "\w+" already exists', r'schema "public" already exists',
    r'COMMENT ON EXTENSION', r'Command was: COMMENT ON', r'errors ignored on restore', r'warning: ',
    r'from TOC entry \d+;', r'Command was:', r'could not execute query: ERROR:  must be owner of schema public',
    r'unrecognized configuration parameter "transaction_timeout"',)]


class Backups:
    def __init__(self, db, store, tak, root):
        self.db, self.store, self.tak, self.root = db, store, tak, root
        os.makedirs(root, mode=0o700, exist_ok=True)

    # ---------------- list ----------------

    def _dir(self, bid):
        if not ID_RE.match(bid or ''):
            raise JobError('Not a backup id.')
        return os.path.join(self.root, bid)

    def meta(self, bid):
        try:
            with open(os.path.join(self._dir(bid), 'meta.json'), encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def save_meta(self, bid, m):
        p = os.path.join(self._dir(bid), 'meta.json')
        with open(p + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(m, f, indent=1, default=str)
        os.chmod(p + '.tmp', 0o600)
        os.replace(p + '.tmp', p)

    def list(self):
        out = []
        for d in sorted(os.listdir(self.root), reverse=True):
            if ID_RE.match(d) and os.path.isfile(os.path.join(self.root, d, 'cot.dump')):
                m = self.meta(d) or {'id': d}
                m['size'] = os.path.getsize(os.path.join(self.root, d, 'cot.dump'))
                out.append(m)
        return out

    def last_good(self):
        for m in self.list():
            if m.get('ok', True) and m.get('kind') != 'upload':
                return m
        return None

    def disk(self):
        st = os.statvfs(self.root)
        return {'free': st.f_bavail * st.f_frsize, 'total': st.f_blocks * st.f_frsize}

    @staticmethod
    def db_disk():
        """Free space where the database keeps its files, when the installer could show it to TDBM (read-only
        mount at /pgdata); None when the database is on another server."""
        p = os.environ.get('TDBM_PGDATA', '/pgdata')
        if not os.path.isdir(p) or not os.path.ismount(p) and not os.environ.get('TDBM_PGDATA'):
            return None
        try:
            st = os.statvfs(p)
        except OSError:
            return None
        return {'free': st.f_bavail * st.f_frsize, 'total': st.f_blocks * st.f_frsize}

    def room_for_copy(self, size, what):
        """Raises JobError when the database disk cannot take a full copy of `size` bytes (plus a margin)."""
        dd = self.db_disk()
        if dd is None or not size:
            return
        need = int(size * 1.2) + 512 * 1024 * 1024
        if dd['free'] < need:
            raise JobError('Not enough free disk on the database server for %s: %s free, about %s needed. Free some space '
                           '(old database copies on the Backups tab, CoT cleanup, VACUUM FULL) first.' % (what, human(dd['free']), human(need)))

    # ---------------- make ----------------

    def create(self, job, user, label='', kind='manual', verify=False):
        info = self.db.info(fresh=True)
        if not info.get('ok'):
            raise JobError(info.get('error') or 'The database is not reachable.')
        free = self.disk()['free']
        need = int(info['size'] * 0.6) + 200 * 1024 * 1024
        if free < need:
            raise JobError('Not enough free disk for a backup: %s free, about %s needed. Delete old backups first.'
                           % (human(free), human(need)))
        bid = time.strftime('b%Y%m%d-%H%M%S', time.gmtime())
        while os.path.exists(os.path.join(self.root, bid)):
            time.sleep(1)
            bid = time.strftime('b%Y%m%d-%H%M%S', time.gmtime())
        d = os.path.join(self.root, bid)
        os.makedirs(os.path.join(d, 'config'), mode=0o700)
        job.say('Backup %s of database "%s" on %s:%s (PostgreSQL %s, %s)'
                % (bid, info['dbname'], info['host'], info['port'], info['version'], human(info['size'])))
        dump = os.path.join(d, 'cot.dump')
        tool = self.db.tool('pg_dump')
        job.say('Running pg_dump %s (TAK Server keeps running) ...' % os.path.basename(os.path.dirname(os.path.dirname(tool))))
        t0 = time.time()
        cmd = [tool, '-Fc', '-Z', '6', '--no-password', '-N', UNDO_SCHEMA, '-d', info['dbname'], '-f', dump]
        r = subprocess.run(cmd, env=self.db.env(), capture_output=True, text=True, timeout=6 * 3600)
        if r.returncode != 0:
            shutil.rmtree(d, ignore_errors=True)
            raise JobError('pg_dump failed: %s' % (r.stderr.strip()[-600:] or r.returncode))
        os.chmod(dump, 0o600)
        size = os.path.getsize(dump)
        job.say('Dump written: %s in %d s' % (human(size), time.time() - t0))
        toc = self.toc_count(dump)
        if toc <= 0:
            shutil.rmtree(d, ignore_errors=True)
            raise JobError('pg_restore cannot read the dump back; the backup was removed.')
        job.say('Read back OK: %d objects in the archive' % toc)
        for src, name in ((os.path.join(self.tak.base, 'CoreConfig.xml'), 'CoreConfig.xml'),
                          (os.path.join(self.tak.base, 'UserAuthenticationFile.xml'), 'UserAuthenticationFile.xml'),
                          (os.path.join(self.tak.base, 'retention', 'retention-policy.yml'), 'retention-policy.yml')):
            try:
                shutil.copyfile(src, os.path.join(d, 'config', name))
                os.chmod(os.path.join(d, 'config', name), 0o600)
            except OSError:
                pass
        counts = {r['name']: int(r['live']) for r in self.db.tables()}
        m = {'id': bid, 'label': (label or '').strip()[:120], 'kind': kind, 'user': user,
             'created': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'host': info['host'], 'dbname': info['dbname'],
             'pg': info['version'], 'pgMajor': info['major'], 'postgis': info.get('postgis'), 'schema': info.get('schema'),
             'takVersion': self.tak.version(), 'dbSize': info['size'], 'toc': toc, 'counts': counts, 'ok': True,
             'seconds': int(time.time() - t0)}
        self.save_meta(bid, m)
        job.say('Backup kept in /data/backups/%s' % bid)
        if verify:
            self.verify(job, bid)
        return {'id': bid, 'size': size}

    SUSPECT = [
        (re.compile(r"^\s*DO\s+(\$|'|E'|LANGUAGE\b)", re.I | re.M), 'runs a block of code'),
        (re.compile(r'\bPROGRAM\b', re.I), 'runs a program on the database server'),
        (re.compile(r'\bLANGUAGE\s+(c|internal|plperlu|plpython\w*u|pltclu|plsh)\b', re.I), 'adds server code in an unsafe language'),
        (re.compile(r'\bALTER\s+SYSTEM\b', re.I), 'changes the PostgreSQL server settings'),
        (re.compile(r'\b(CREATE|ALTER|DROP)\s+(ROLE|USER|GROUP)\b', re.I), 'changes database users'),
        (re.compile(r'\bCREATE\s+EVENT\s+TRIGGER\b', re.I), 'adds an event trigger'),
        (re.compile(r"\bCOPY\b[^;]*\b(TO|FROM)\s+(E?'|\$)", re.I), 'reads or writes files on the database server'),
        (re.compile(r'\bSECURITY\s+DEFINER\b', re.I), 'adds a function that runs with its owner\'s rights'),
        (re.compile(r'\b(pg_read_file|pg_read_binary_file|pg_ls_dir|pg_stat_file|pg_ls_\w+|pg_file_\w+|lo_import|lo_export|lo_put|lo_from_bytea|'
                    r'dblink\w*|pg_execute_server_program)\b', re.I),
         'reads or writes server files or other servers'),
        (re.compile(r'\b((query|cursor|database|schema)_to_xml\w*|ts_stat)\b', re.I), 'runs SQL that is written as text'),
        (re.compile(r'\bCREATE\s+EXTENSION\b(?!\s+IF\s+NOT\s+EXISTS\s+(postgis\w*|plpgsql|fuzzystrmatch|pgcrypto|"uuid-ossp")(?!\w))'
                    r'(?!\s+(postgis\w*|plpgsql|fuzzystrmatch|pgcrypto|"uuid-ossp")(?!\w))', re.I), 'installs an unexpected extension'),
    ]

    # The only settings pg_dump puts in a dump. standard_conforming_strings can only be on: off changes how text is read.
    SETTING = (r"SET (?:(?:statement_timeout|lock_timeout|idle_in_transaction_session_timeout|transaction_timeout|"
               r"check_function_bodies|xmloption|client_min_messages|row_security|default_tablespace|default_table_access_method|"
               r"default_with_oids|escape_string_warning) = (?:'[^']*'|[\w-]+)|standard_conforming_strings = '?on'?|"
               r"client_encoding = '(?:UTF8|SQL_ASCII|LATIN\d+|WIN125\d|ISO_8859_\d+)')")    # others can hide a backslash inside a letter
    # everything pg_restore writes in the data part besides the rows themselves
    DATA_LINE = re.compile((r"^(--.*|" + SETTING + r";|\\(un)?restrict \w+|"
                            r"SELECT pg_catalog\.set_config\('search_path', '[^']*', false\);|"
                            r"REFRESH MATERIALIZED VIEW [\w.\"]+;|"
                            r"SELECT pg_catalog\.setval\('([^']|'')+', -?\d+, (true|false)\);)?$").encode())
    COPY_LINE = re.compile(rb'^COPY [\w."]+ \([^)]*\) FROM stdin;$')

    # The kinds of statement a dump's schema part is made of. Text is '' here and comments are gone (see statements()).
    SCHEMA_STATEMENT = re.compile(
        r"SET \w+ = [\w'-]+$|SELECT pg_catalog\.set_config\('', '', false\)$|REFRESH MATERIALIZED VIEW [\w.\"]+$|"
        r"CREATE (OR REPLACE )?(UNLOGGED TABLE|TABLE|(UNIQUE )?INDEX|SEQUENCE|(RECURSIVE )?VIEW|MATERIALIZED VIEW|SCHEMA|TYPE|DOMAIN|"
        r"FUNCTION|PROCEDURE|AGGREGATE|(CONSTRAINT )?TRIGGER|RULE|STATISTICS|CAST|OPERATOR|COLLATION|TEXT SEARCH|POLICY|EXTENSION)\b|"
        r"ALTER (TABLE|INDEX|SEQUENCE|VIEW|MATERIALIZED VIEW|SCHEMA|TYPE|DOMAIN|FUNCTION|PROCEDURE|AGGREGATE|TRIGGER|STATISTICS|"
        r"OPERATOR|COLLATION|TEXT SEARCH|DEFAULT PRIVILEGES)\b|"
        r"(COMMENT ON|GRANT|REVOKE)\b|"
        r"SELECT \* FROM pg_catalog\.pg_restore_\w+_stats\([\w\s':.,\"\[\]-]*\)$", re.I)

    @staticmethod
    def statements(text):
        """The statements of a dump's SQL as PostgreSQL would split it, without comments: pairs of (every text emptied
        and spaces single, as written). None when a quote or a comment isn't closed or a text hides what it says."""
        text = re.sub(r'^\\(un)?restrict \w+$', '', text, flags=re.M)      # lines for psql that pg_restore adds itself
        kept, out, odd = [], [], []

        def keep(m):
            if m.group('comment'):
                return ' '
            if m.group(0)[0] in 'eE' and re.search(r'\\[^\\]', m.group(0).replace('\\\\', '')):
                odd.append(1)               # pg_dump only ever writes \\ there; \x5f and the like can spell a hidden name
            kept.append(m.group(0))
            return '\0%d\0' % (len(kept) - 1)

        if '\0' in text:
            return None
        for part in LEX.sub(keep, text).split(';'):
            # pg_dump puts every name with letters past ASCII in quotes
            if re.search(r"""/\*|\*/|['"]|\$\w*\$|\bU&|\d[eE]\0|[^\0-\x7e]""", part, re.I):
                return None
            bare = re.sub('\0(\\d+)\0', lambda m: kept[int(m.group(1))] if kept[int(m.group(1))][0] == '"' else "''", part)
            bare = re.sub(r'\s+', ' ', bare).strip()
            if bare:
                out.append((bare, re.sub('\0(\\d+)\0', lambda m: kept[int(m.group(1))], part).strip()))
        return None if odd else out

    def suspect(self, bare, full):
        """What is wrong with one statement of a dump's schema part, or None."""
        if not self.SCHEMA_STATEMENT.match(bare) or bare[:4].upper() == 'SET ' and not re.fullmatch(self.SETTING, full):
            return 'runs a statement that does not belong in a backup (%s)' % ' '.join(bare.split(' ')[:3])[:60]
        if re.match(r'SELECT pg_catalog\.set_config\b', bare, re.I) and not re.fullmatch(
                r"SELECT pg_catalog\.set_config\('search_path', '[^']*', false\)", full):
            return 'changes a database setting'
        if re.match(r'(COMMENT ON|GRANT|REVOKE|SELECT)\b', bare, re.I):      # only words, nothing that runs
            return None
        if re.match(r'CREATE (OR REPLACE )?(FUNCTION|PROCEDURE)\b', bare, re.I):
            langs = re.findall(r"""\bLANGUAGE ?("[^"]*"|''|[^\s,()]+)""", bare, re.I)
            if set(x.strip('"').lower() for x in langs) - {'sql', 'plpgsql'}:
                return 'adds server code in an unsafe language'
            if re.search(r"\bAS\s+E'", full, re.I):         # pg_dump never writes a function's code that way
                return 'adds a function with its code written in an unusual way'
        plain = re.sub(r'/\*.*?\*/|--[^\n\r]*', ' ', full, flags=re.S)           # comments inside a function's code
        return next((why for rx, why in self.SUSPECT if rx.search(full) or rx.search(plain)), None)

    def screen(self, dump):
        """Problems found in an uploaded dump, before anything restores it (a dump is SQL that runs as the
        database user TAK Server uses, which is a superuser on a standard TAK Server)."""
        try:
            tool = self.db.tool('pg_restore')
        except DbError:
            tool = 'pg_restore'
        found = []
        r = subprocess.run([tool, '--schema-only', '-f', '-', dump], capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            return ['pg_restore cannot read its schema']
        text = r.stdout
        if '/18/' in tool or not re.search(r'/1[3-7]/', tool):       # 18 and newer can also hold planner statistics
            r = subprocess.run([tool, '--statistics-only', '-f', '-', dump], capture_output=True, text=True, timeout=1800)
            if r.returncode != 0:
                return ['pg_restore cannot read its statistics']
            text += r.stdout
        parts = self.statements(text)
        if parts is None:
            found.append('has a quote or a comment that is not closed, or a hidden name')
        for bare, full in parts or []:
            why = self.suspect(bare, full)
            if why and why not in found:
                found.append(why)
        # the data part: the rows of each table, and between them only lines pg_dump itself writes
        p = subprocess.Popen([tool, '--data-only', '-f', '-', dump], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            rows = False
            for raw in p.stdout:
                line = raw.rstrip(b'\r\n')
                if rows:
                    if line == b'\\.':
                        rows = False
                    elif line == b'--':         # the next part's heading: these rows never ended
                        found.append('loads data in an unusual way')
                        break
                elif self.COPY_LINE.match(line):
                    rows = True
                elif not self.DATA_LINE.match(line):
                    found.append('runs other statements while loading data')
                    break
            else:
                if p.wait() != 0:
                    found.append('has data that cannot be read')
        finally:
            p.kill()
            p.wait()
        return found

    def toc_count(self, dump):
        try:
            tool = self.db.tool('pg_restore')
        except DbError:
            tool = 'pg_restore'
        r = subprocess.run([tool, '--list', dump], capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            return -1
        return sum(1 for ln in r.stdout.splitlines() if ln.strip() and not ln.startswith(';'))

    # ---------------- check ----------------

    def verify(self, job, bid):
        """Restores the backup into a scratch database, counts the rows, and removes it again."""
        d = self._dir(bid)
        dump = os.path.join(d, 'cot.dump')
        m = self.meta(bid) or {'id': bid}
        job.say('Checking backup %s: restore into a scratch database' % bid)
        if not self.db.can_swap():
            toc = self.toc_count(dump)
            ok = toc > 0
            m['verified'] = {'time': now(), 'ok': ok, 'level': 'archive',
                             'detail': 'Archive reads back (%d objects). A full test restore needs the database user to be '
                                       'allowed to create databases.' % toc}
            self.save_meta(bid, m)
            job.say(m['verified']['detail'])
            if not ok:
                raise JobError('The archive cannot be read.')
            return m['verified']
        try:
            self.room_for_copy(m.get('dbSize') or self.db.info().get('size'), 'a full test restore')
        except JobError as e:
            toc = self.toc_count(dump)
            m['verified'] = {'time': now(), 'ok': toc > 0, 'level': 'archive',
                             'detail': 'Archive reads back (%d objects). Full test restore skipped: %s' % (toc, e)}
            self.save_meta(bid, m)
            job.say(m['verified']['detail'])
            return m['verified']
        scratch = '%s_tdbm_check' % self.db.dbname
        self._drop_db(scratch, job)
        try:
            self._create_db(scratch, job)
            errors = self._restore_into(scratch, dump, job)
            counts = self.db.exact_counts(scratch)
            job.say('Restored: %d tables, %s rows' % (len(counts), '{:,}'.format(sum(counts.values()))))
            missing = sorted(t for t in (m.get('counts') or {}) if t not in counts and t != 'spatial_ref_sys')
            detail = 'Test restore worked: %d tables, %s rows.' % (len(counts), '{:,}'.format(sum(counts.values())))
            ok = not errors and not missing
            if errors:
                detail = 'The test restore reported errors: ' + '; '.join(errors[:3])
            if missing:
                detail += ' Missing tables: ' + ', '.join(missing)
            m['verified'] = {'time': now(), 'ok': ok, 'level': 'restore', 'detail': detail, 'counts': counts}
            self.save_meta(bid, m)
            job.say(detail)
            if not ok:
                raise JobError(detail)
            return {'ok': ok, 'detail': detail}
        finally:
            self._drop_db(scratch, job)

    # ---------------- databases ----------------

    def _admin(self):
        return self.db.connect('postgres', autocommit=True)

    def _create_db(self, name, job):
        src = self.db.one("SELECT pg_encoding_to_char(encoding) AS enc, datcollate, datctype, pg_get_userbyid(datdba) AS owner "
                          "FROM pg_database WHERE datname = %s", (self.db.dbname,), dbname='postgres')
        with self._admin() as c:
            q = sql.SQL('CREATE DATABASE {} WITH TEMPLATE template0 ENCODING {} LC_COLLATE {} LC_CTYPE {}').format(
                sql.Identifier(name), sql.Literal(src['enc']), sql.Literal(src['datcollate']), sql.Literal(src['datctype']))
            c.execute(q)
        job.say('Created database %s' % name)

    def _drop_db(self, name, job=None):
        with self._admin() as c:
            if c.execute('SELECT 1 FROM pg_database WHERE datname = %s', (name,)).fetchone():
                c.execute('SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()', (name,))
                c.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(name)))
                if job:
                    job.say('Removed database %s' % name)

    def _restore_into(self, name, dump, job):
        tool = self.db.tool('pg_restore')
        job.say('pg_restore into %s ...' % name)
        t0 = time.time()
        r = subprocess.run([tool, '--no-password', '--no-owner', '-d', name, '-j', '2', dump], env=self.db.env(),
                           capture_output=True, text=True, timeout=12 * 3600)
        errors = []
        for ln in r.stderr.splitlines():
            if 'error' not in ln.lower():
                continue
            if any(p.search(ln) for p in HARMLESS):
                continue
            errors.append(ln.strip()[:300])
        job.say('pg_restore finished in %d s (%s)' % (time.time() - t0, 'no errors' if not errors else '%d errors' % len(errors)))
        for e in errors[:10]:
            job.say('  ' + e)
        if r.returncode != 0 and not errors:
            job.say('  (only known-harmless messages, e.g. about the PostGIS extension owner)')
        return errors

    def copies(self):
        """Databases TDBM kept from restores: [{'name', 'size', 'kind', 'time'}]."""
        pre = self.db.dbname + '_tdbm_'
        rows = self.db.query("SELECT datname AS name, pg_database_size(datname) AS size FROM pg_database WHERE datname LIKE %s "
                             "ORDER BY datname DESC", (pre.replace('_', r'\_') + '%',), dbname='postgres')
        for r in rows:
            m = re.match(r'^.*_tdbm_(\w+?)_(\d{8}_\d{6})$', r['name'])
            r['kind'] = m.group(1) if m else 'other'
            r['time'] = m.group(2) if m else ''
        return rows

    def drop_copy(self, name, job):
        if not name.startswith(self.db.dbname + '_tdbm_') or name == self.db.dbname:
            raise JobError('Only database copies TDBM made can be removed here.')
        self._drop_db(name, job)

    # ---------------- restore ----------------

    def restore(self, job, bid, user, test_only=False, restart=True):
        d = self._dir(bid)
        dump = os.path.join(d, 'cot.dump')
        if not os.path.isfile(dump):
            raise JobError('That backup has no cot.dump.')
        if not self.db.can_swap():
            raise JobError('The database user in CoreConfig.xml may not create or rename databases, so TDBM cannot '
                           'restore safely here. Restore with pg_restore as the PostgreSQL superuser instead.')
        m = self.meta(bid) or {}
        info = self.db.info(fresh=True)
        if m.get('pgMajor') and info.get('major') and m['pgMajor'] > info['major']:
            raise JobError('The backup is from PostgreSQL %s, newer than this server (%s). It cannot be restored here.'
                           % (m['pgMajor'], info['major']))
        if m.get('schema') and info.get('schema') and str(m['schema']) != str(info['schema']):
            job.say('NOTE: the backup is TAK schema %s, the live database is %s. TAK Server updates an older schema '
                    'when it starts; a newer one may need the matching TAK Server version.' % (m['schema'], info['schema']))
        toc = self.toc_count(dump)
        if toc <= 0:
            raise JobError('pg_restore cannot read this backup.')
        job.say('Backup %s reads back: %d objects' % (bid, toc))
        self.room_for_copy(m.get('dbSize') or info.get('size'), 'restoring into a new database')
        stamp = time.strftime('%Y%m%d_%H%M%S', time.gmtime())
        live = self.db.dbname
        new = '%s_tdbm_new_%s' % (live, stamp)
        if test_only:
            new = '%s_tdbm_test_%s' % (live, stamp)
        self._create_db(new, job)
        try:
            errors = self._restore_into(new, dump, job)
            if errors:
                raise JobError('The restore reported errors, so the live database was not touched. ' + errors[0])
            counts = self.db.exact_counts(new)
            job.say('The restored copy has %d tables and %s rows' % (len(counts), '{:,}'.format(sum(counts.values()))))
            for t in ('cot_router', 'mission', 'resource', 'groups', 'client_endpoint'):
                if t in counts:
                    job.say('  %-16s %s rows' % (t, '{:,}'.format(counts[t])))
        except Exception:
            self._drop_db(new, job)
            raise
        if test_only:
            job.say('Test copy kept as database "%s" (Backups tab > Database copies). The live database was not touched.' % new)
            return {'test': new, 'counts': counts}
        # ---- safety backup of the live database, then swap
        job.say('Safety backup of the live database first ...')
        try:
            sb = self.create(job, user, 'Before restoring %s' % bid, kind='safety')
        except Exception:
            self._drop_db(new, job)
            raise
        old = '%s_tdbm_before_%s' % (live, stamp)
        stopped = False
        try:
            if restart and self.tak.ctl_enabled:
                job.say('Stopping TAK Server ...')
                self.tak.control('stop')
                stopped = True
                job.say('TAK Server stopped')
            elif restart:
                job.say('TDBM cannot stop TAK Server here: TAK Server is disconnected for a moment and reconnects to '
                        'the restored database. Restart TAK Server afterwards.')
            self.swap(live, old, new, job)
        except Exception:
            # the live database is untouched unless swap() said otherwise
            if stopped:
                job.say('Starting TAK Server again ...')
                try:
                    self.tak.control('start')
                except Exception as e:
                    job.say('Could not start TAK Server: %s' % e)
            self._drop_db(new, job)
            raise
        state = {'time': now(), 'user': user, 'backup': bid, 'old': old, 'safety': sb['id']}
        for c in self.store.changes():      # their undo copies stayed in the database from before
            if c.get('state') == 'done' and c.get('steps'):
                self.store.update_change(c['id'], state='before restore')
        self.store.cache('restore', state)
        if stopped:
            job.say('Starting TAK Server ...')
            self.tak.control('start')
            job.say('Waiting for TAK Server to answer ...')
            job.say('TAK Server is up' if self.tak.wait_up(say=job.say) else
                    'TAK Server did not answer within 7 minutes: check it (journalctl -u takserver / docker logs takserver).')
        job.say('Restored backup %s. The database from before is kept as "%s": "Roll back" on the Backups tab swaps it back.'
                % (bid, old))
        return state

    def swap(self, live, old, new, job):
        """Renames live -> old and new -> live. TAK Server's connections to the live database are closed first."""
        with self.db.lock, self._admin() as c:
            c.execute(sql.SQL('ALTER DATABASE {} ALLOW_CONNECTIONS false').format(sql.Identifier(live)))
            try:
                for attempt in range(10):
                    c.execute('SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()', (live,))
                    time.sleep(1)
                    left = c.execute('SELECT count(*) FROM pg_stat_activity WHERE datname = %s', (live,)).fetchone()[0]
                    if not left:
                        break
                else:
                    raise JobError('Connections to %s did not close; nothing was swapped.' % live)
                c.execute(sql.SQL('ALTER DATABASE {} RENAME TO {}').format(sql.Identifier(live), sql.Identifier(old)))
                job.say('Live database renamed to %s' % old)
                try:
                    c.execute(sql.SQL('ALTER DATABASE {} RENAME TO {}').format(sql.Identifier(new), sql.Identifier(live)))
                except psycopg.Error:
                    c.execute(sql.SQL('ALTER DATABASE {} RENAME TO {}').format(sql.Identifier(old), sql.Identifier(live)))
                    raise
                job.say('Restored database is now "%s"' % live)
                c.execute(sql.SQL('ALTER DATABASE {} ALLOW_CONNECTIONS true').format(sql.Identifier(live)))
            finally:
                for n in (old, live):
                    try:
                        c.execute(sql.SQL('ALTER DATABASE {} ALLOW_CONNECTIONS true').format(sql.Identifier(n)))
                    except psycopg.Error:
                        pass
        self.db._info_cache = (0, None)

    def rollback(self, job, user, restart=True):
        st = self.store.cache('restore') or {}
        old = st.get('old')
        if not old:
            raise JobError('There is no restore to roll back.')
        exists = self.db.one('SELECT 1 AS x FROM pg_database WHERE datname = %s', (old,), dbname='postgres')
        if not exists:
            raise JobError('The database from before the restore (%s) is gone.' % old)
        live = self.db.dbname
        stamp = time.strftime('%Y%m%d_%H%M%S', time.gmtime())
        aside = '%s_tdbm_rolledback_%s' % (live, stamp)
        stopped = False
        if restart and self.tak.ctl_enabled:
            job.say('Stopping TAK Server ...')
            self.tak.control('stop')
            stopped = True
        try:
            self.swap(live, aside, old, job)
        finally:
            if stopped:
                job.say('Starting TAK Server ...')
                self.tak.control('start')
        self.store.cache('restore', {'time': now(), 'user': user, 'rolledBack': st.get('backup'), 'old': None, 'aside': aside})
        if stopped:
            job.say('TAK Server is up' if self.tak.wait_up(say=job.say) else 'TAK Server did not answer within 7 minutes.')
        job.say('Rolled back. The restored database is kept as "%s" until you remove it.' % aside)
        return {'aside': aside}

    # ---------------- keep / remove ----------------

    def delete(self, bid):
        shutil.rmtree(self._dir(bid))

    def prune(self, say=print):
        s = self.store.settings()['retention']
        items = self.list()
        sched = [m for m in items if m.get('kind') == 'scheduled' or (not s['keepManual'] and m.get('kind') in ('manual', 'upload'))]
        safety = [m for m in items if m.get('kind') == 'safety']
        cut = time.time() - s['days'] * 86400
        removed = []
        for i, m in enumerate(sched):
            if i >= s['keep'] or (i > 0 and _ts(m.get('created')) < cut):
                removed.append(m['id'])
        for i, m in enumerate(safety):
            if i >= 3 and _ts(m.get('created')) < cut:
                removed.append(m['id'])
        for bid in removed:
            try:
                self.delete(bid)
                say('Removed old backup %s (retention)' % bid)
            except OSError:
                pass
        return removed

    def due(self):
        """True when a scheduled backup should run now."""
        sch = self.store.settings()['schedule']
        if not sch.get('enabled'):
            return False
        h, mi = map(int, sch['time'].split(':'))
        nowt = datetime.datetime.now(datetime.timezone.utc)
        slot = nowt.replace(hour=h, minute=mi, second=0, microsecond=0)
        if slot > nowt:
            slot -= datetime.timedelta(days=1)
        if sch['every'] == 'weekly':
            while slot.weekday() != int(sch.get('weekday', 0)):
                slot -= datetime.timedelta(days=1)
        if (nowt - slot).total_seconds() > 6 * 3600:
            return False
        for m in self.list():
            if m.get('kind') == 'scheduled' and _ts(m.get('created')) >= slot.timestamp():
                return False
        last_try = self.store.cache('schedule-try') or {}
        if last_try.get('slot') == slot.isoformat() and last_try.get('n', 0) >= 3:
            return False
        self.store.cache('schedule-try', {'slot': slot.isoformat(), 'n': last_try.get('n', 0) + 1
                                          if last_try.get('slot') == slot.isoformat() else 1})
        return True

    # ---------------- download / upload ----------------

    def tar_stream(self, bid):
        """A .tar of the backup folder, written as it is sent (a big dump is never held in memory)."""
        d = self._dir(bid)

        def gen():
            for root, dirs, files in os.walk(d):
                dirs.sort()
                for fn in sorted(files):
                    p = os.path.join(root, fn)
                    ti = tarfile.TarInfo(os.path.join('TDBM-' + bid, os.path.relpath(p, d)))
                    st = os.stat(p)
                    ti.size, ti.mtime, ti.mode = st.st_size, int(st.st_mtime), 0o600
                    yield ti.tobuf(format=tarfile.PAX_FORMAT)
                    sent = 0
                    with open(p, 'rb') as f:
                        while True:
                            b = f.read(1024 * 1024)
                            if not b:
                                break
                            sent += len(b)
                            yield b
                    if sent != ti.size:
                        raise OSError('%s changed while it was sent' % fn)
                    if ti.size % 512:
                        yield b'\0' * (512 - ti.size % 512)
            yield b'\0' * 1024
        return gen()

    def tar_size(self, bid):
        d = self._dir(bid)
        n = 1024
        for root, dirs, files in os.walk(d):
            for fn in files:
                p = os.path.join(root, fn)
                ti = tarfile.TarInfo(os.path.join('TDBM-' + bid, os.path.relpath(p, d)))
                ti.size = os.path.getsize(p)
                n += len(ti.tobuf(format=tarfile.PAX_FORMAT)) + ti.size + ((512 - ti.size % 512) % 512)
        return n

    def upload(self, path, name, user):
        """Takes a TDBM backup (.tar) or a pg_dump custom-format file and makes it a backup."""
        bid = time.strftime('b%Y%m%d-%H%M%S-up', time.gmtime())
        while os.path.exists(os.path.join(self.root, bid)):      # two uploads in the same second
            bid = time.strftime('b%Y%m%d-%H%M%S-up', time.gmtime()) + secrets.token_hex(2)
        d = os.path.join(self.root, bid)
        os.makedirs(os.path.join(d, 'config'), mode=0o700)
        try:
            with open(path, 'rb') as f:
                head = f.read(512)
            meta = {}
            if head.startswith(b'PGDMP'):
                shutil.move(path, os.path.join(d, 'cot.dump'))
            elif tarfile.is_tarfile(path):
                got = False
                with tarfile.open(path) as t:
                    for mbr in t.getmembers():
                        if not mbr.isfile():
                            continue
                        base = os.path.basename(mbr.name)
                        parent = os.path.basename(os.path.dirname(mbr.name))
                        if base == 'cot.dump':
                            dest = os.path.join(d, 'cot.dump')
                            got = True
                        elif base == 'meta.json':
                            meta = json.load(t.extractfile(mbr))
                            continue
                        elif parent == 'config' and base in ('CoreConfig.xml', 'UserAuthenticationFile.xml', 'retention-policy.yml'):
                            dest = os.path.join(d, 'config', base)
                        else:
                            continue
                        with t.extractfile(mbr) as src, open(dest, 'wb') as out:
                            shutil.copyfileobj(src, out, 1024 * 1024)
                        os.chmod(dest, 0o600)
                if not got:
                    raise JobError('The .tar has no cot.dump: it is not a TDBM backup.')
            else:
                raise JobError('Upload a TDBM backup (.tar) or a pg_dump custom-format file (pg_dump -Fc). '
                               'Plain .sql dumps are not supported.')
            toc = self.toc_count(os.path.join(d, 'cot.dump'))
            if toc <= 0:
                raise JobError('pg_restore cannot read that file.')
            bad = self.screen(os.path.join(d, 'cot.dump'))
            if bad:
                raise JobError('This file is refused: restoring it would do things a TAK Server backup never does ('
                               + '; '.join(bad[:5]) + '). Only use backups made by TDBM or pg_dump of a TAK Server database.')
            meta = meta if isinstance(meta, dict) else {}
            keep = {}           # an uploaded meta.json is not trusted: only known fields, of the right kind
            for k in ('created', 'host', 'dbname', 'pg', 'postgis', 'schema', 'takVersion', 'label'):
                if isinstance(meta.get(k), (str, int)) and not isinstance(meta.get(k), bool):
                    keep[k] = re.sub(r'[\x00-\x1f\x7f<>"]', '', str(meta[k]))[:120]
            for k in ('pgMajor', 'dbSize'):
                if isinstance(meta.get(k), int) and not isinstance(meta.get(k), bool):
                    keep[k] = meta[k]
            if isinstance(meta.get('counts'), dict):
                keep['counts'] = {str(t)[:63]: v for t, v in list(meta['counts'].items())[:500] if isinstance(v, int)}
            if keep.get('created') and not re.match(r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$', keep['created']):
                keep.pop('created')
            m = {'id': bid, 'label': keep.pop('label', None) or 'Uploaded: %s' % os.path.basename(name)[:80], 'kind': 'upload',
                 'user': user, 'uploaded': now(), 'created': keep.pop('created', None) or now(), 'toc': toc, 'ok': True,
                 'originalCreated': keep.get('created')}
            m.update(keep)
            self.save_meta(bid, m)
            return m
        except Exception:
            shutil.rmtree(d, ignore_errors=True)
            raise


def _ts(iso):
    try:
        return calendar.timegm(time.strptime(iso, '%Y-%m-%dT%H:%M:%SZ'))
    except (TypeError, ValueError):
        return 0


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def human(n):
    n = float(n or 0)
    for u in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or u == 'TB':
            return ('%d %s' % (n, u)) if u == 'B' else ('%.1f %s' % (n, u))
        n /= 1024
