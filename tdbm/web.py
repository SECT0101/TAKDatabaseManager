# SPDX-License-Identifier: AGPL-3.0-or-later
"""TDBM: the HTTP side.

Sign-in is the same as TDCPC Web (TDBM_AUTH, set by the installer):
  authentik  Caddy lets a request through only after Authentik's forward-auth check (group
             "authentik Admins") and hands on the user name in X-Authentik-Username.
  local      TDBM's own admin accounts (auth.py) and a session cookie.

Safety rules every change follows:
  * Maintenance Mode must be on (it turns itself off after a set time).
  * Every cleanup is previewed first; apply needs that preview's token, and a typed
    confirmation when it removes 50 rows or more. It refuses if the database grew a lot meanwhile.
  * Every database change keeps an undo copy (db.Change); every directory change keeps what is
    needed to undo it.
  * Everything goes in the audit log.
"""
import csv
import datetime
import decimal
import uuid
import io
import json
import os
import re
import secrets
import tempfile
import threading
import time
from xml.sax.saxutils import escape

import psycopg
from flask.json.provider import DefaultJSONProvider
from flask import Flask, Response, abort, jsonify, redirect, request, send_from_directory, session, stream_with_context

from . import __build__, __version__, access, cleanup, db as dbm, maint
from .auth import Admins
from .backups import Backups
from .db import Change, Database, DbError
from .directory import Directory, DirError
from .inventory import Inventory
from .jobs import JobError, Jobs
from .store import Store
from .tak import TakError, TakServer

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIRM_AT = 50          # rows; from here on the admin types the confirmation


class Refused(Exception):
    pass


def create_app():
    data_dir = os.environ.get('TDBM_DATA', '/data')
    store = Store(data_dir)
    os.environ['TMPDIR'] = store.path('tmp')
    tak = TakServer(base=os.environ.get('TDBM_TAK_DIR', '/tak'), cert_password=os.environ.get('TDBM_TAK_CERT_PASSWORD', ''),
                    api_host=os.environ.get('TDBM_TAK_API_HOST', '127.0.0.1'), ctl_dir=store.path('ctl'),
                    ctl_enabled=os.environ.get('TDBM_TAK_CONTROL') == '1')
    db = Database(os.path.join(tak.base, 'CoreConfig.xml'), os.environ.get('TDBM_DB_HOST', ''), os.environ.get('TDBM_DB_PORT', ''))
    backups = Backups(db, store, tak, store.path('backups'))
    directory = Directory(os.environ.get('TDBM_GROUPS', 'off'),
                          access.Authentik(os.environ.get('TDBM_AK_URL', ''), os.environ.get('TDBM_AK_TOKEN', '')),
                          os.environ.get('TDBM_UAF', os.path.join(tak.base, 'UserAuthenticationFile.xml')),
                          store.path('uaf-backups'))
    inv = Inventory(db, store, tak, backups, directory)
    console = maint.Console(db)
    admins = Admins(data_dir)
    auth_mode = 'authentik' if os.environ.get('TDBM_AUTH') == 'authentik' else 'local'
    dev_user = os.environ.get('TDBM_DEV_USER', '')       # local testing only, never set in the container
    previews = {}

    def audit(user, action, detail=None, change=None):
        store.audit(user, action, detail, change)

    jobs = Jobs(store, audit)

    app = Flask(__name__, static_folder=None)
    app.json = _Json(app)
    if os.environ.get('TDBM_BEHIND_PROXY') == '1':
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.config['MAX_CONTENT_LENGTH'] = int(os.environ.get('TDBM_MAX_UPLOAD_MB', '51200')) * 1024 * 1024
    key_path = store.path('secret.key')
    if not os.path.exists(key_path):
        with open(key_path, 'w') as f:
            f.write(secrets.token_hex(32))
        os.chmod(key_path, 0o600)
    with open(key_path) as f:
        app.secret_key = f.read().strip()
    app.config.update(SESSION_COOKIE_NAME='tdbm_session', SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SECURE=os.environ.get('TDBM_COOKIE_SECURE', '1') == '1',
                      SESSION_COOKIE_SAMESITE='Strict', PERMANENT_SESSION_LIFETIME=datetime.timedelta(hours=12))

    # ---------------- background: schedule, retention, expiry ----------------

    def _loop():
        time.sleep(20)
        while True:
            try:
                if backups.due() and not jobs.busy:
                    sch = store.settings()['schedule']
                    jobs.start('backup', 'Scheduled backup', 'scheduler',
                               lambda job: _scheduled(job, sch.get('verify')))
                _expire_undo()
            except Exception as e:      # never let the scheduler die
                app.logger.warning('scheduler: %s', e)
            time.sleep(60)

    def _scheduled(job, verify):
        r = backups.create(job, 'scheduler', 'Scheduled', kind='scheduled', verify=verify)
        backups.prune(job.say)
        return r

    def _expire_undo():
        keep = store.settings()['undoDays'] * 86400
        for c in store.changes():
            if c.get('state') == 'done' and c.get('steps') and _age(c['time']) > keep:
                try:
                    dbm.drop_undo(db, c)
                    store.update_change(c['id'], state='expired')
                except (DbError, psycopg.Error):
                    break

    threading.Thread(target=_loop, daemon=True).start()

    # ---------------- sign-in and request checks ----------------

    proxy_key = os.environ.get('TDBM_PROXY_KEY', '')

    # Own sign-ins: the cookie holds only a random session id and TDBM keeps the list, so signing out, a password
    # change or removing an admin ends a session at once (also in a copied cookie). The list lives in memory:
    # restarting TDBM signs everyone out.
    sessions, sessions_lock = {}, threading.Lock()
    SESSION_HOURS = 12
    PUBLIC_BODY_LIMIT = 64 * 1024

    def _session_user():
        sid = session.get('sid')
        if not isinstance(sid, str):
            return ''
        with sessions_lock:
            s = sessions.get(sid)
            if s and time.time() - s['at'] < SESSION_HOURS * 3600 and s['user'] in admins.names():
                return s['user']
            sessions.pop(sid, None)
        return ''

    def _end_sessions(name, keep=None):
        with sessions_lock:
            for sid in [k for k, v in sessions.items() if v['user'] == name and k != keep]:
                del sessions[sid]

    def user():
        if auth_mode == 'authentik':
            # only Caddy knows this key: a request that did not come through Caddy (and Authentik) gets nobody
            if not proxy_key or not secrets.compare_digest(request.headers.get('X-TDBM-Proxy-Key', '').encode(), proxy_key.encode()):
                return dev_user
            return request.headers.get('X-Authentik-Username') or dev_user
        return _session_user() or dev_user

    OPEN_PATHS = ('/healthz', '/login', '/api/login')

    @app.before_request
    def _guard():
        # anyone not signed in may send at most 64 KB (the sign-in form needs a few hundred bytes); the full
        # upload limit is given back below, after the sign-in check
        request.max_content_length = PUBLIC_BODY_LIMIT
        if request.path in OPEN_PATHS or request.path.startswith('/static/'):
            if request.method not in ('GET', 'HEAD') and request.headers.get('X-TDBM') != '1':
                return Response('Missing request header.', 403, mimetype='text/plain')
            return None
        if not user():
            if auth_mode == 'local' and request.method == 'GET' and not request.path.startswith('/api/'):
                return redirect('/login')
            return Response('Sign in through Authentik first.' if auth_mode == 'authentik' else 'Sign in first.', 401,
                            mimetype='text/plain')
        if request.method not in ('GET', 'HEAD') and request.headers.get('X-TDBM') != '1':
            return Response('Missing request header.', 403, mimetype='text/plain')
        request.max_content_length = app.config['MAX_CONTENT_LENGTH']
        return None

    @app.after_request
    def _headers(resp):
        resp.headers['X-Content-Type-Options'] = 'nosniff'
        resp.headers['X-Frame-Options'] = 'DENY'
        resp.headers['Referrer-Policy'] = 'no-referrer'
        resp.headers['Content-Security-Policy'] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; style-src-attr 'unsafe-inline'; script-src 'self'; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'")
        if request.path.startswith('/api/'):
            resp.headers['Cache-Control'] = 'no-store'
        return resp

    @app.errorhandler(Refused)
    @app.errorhandler(DbError)
    @app.errorhandler(DirError)
    @app.errorhandler(TakError)
    @app.errorhandler(JobError)
    @app.errorhandler(access.AccessError)
    def _known(e):
        return jsonify({'errors': [str(e)]}), 400

    @app.errorhandler(ValueError)
    def _value(e):
        a = e.args[0] if e.args else str(e)
        return jsonify({'errors': a if isinstance(a, list) else [str(a)]}), 400

    @app.errorhandler(psycopg.Error)
    def _pg(e):
        return jsonify({'errors': [dbm.friendly(e)]}), 400

    def body():
        b = request.get_json(silent=True)
        return b if isinstance(b, dict) else {}

    def need_maintenance():
        if not store.maintenance()['on']:
            raise Refused('Turn on Maintenance Mode first (top of the page). Changes are only allowed while it is on.')
        cur = jobs.current
        if cur and cur.get('kind') in ('restore', 'rollback'):
            raise Refused('A %s is running (%s). Wait for it to finish before changing anything.' % (cur['kind'], cur['title']))

    def protected_names():
        p = set(store.settings()['protected'])
        if auth_mode == 'authentik' and user():
            p.add(user())
        return p

    def is_protected(name):
        # names are compared without regard to case: LDAP (and so TAK Server) does the same
        n = (name or '').strip().lower()
        return n in {x.lower() for x in protected_names()} or bool(access.PROTECTED.match(n))

    def confirm(phrase, given):
        if (given or '').strip().upper() != phrase.upper():
            raise Refused('Type %s to confirm.' % phrase)

    # ---------------- pages ----------------

    sdir = os.path.join(HERE, 'static')
    stamp = __version__ + '-' + '%x' % int(max(os.path.getmtime(os.path.join(sdir, f)) for f in os.listdir(sdir)))

    def page(name):
        with open(os.path.join(sdir, name), encoding='utf-8') as f:
            html = f.read().replace('{{v}}', stamp)
        return Response(html, mimetype='text/html', headers={'Cache-Control': 'no-cache'})

    @app.get('/')
    def index():
        return page('index.html')

    @app.get('/static/<path:name>')
    def static_files(name):
        return send_from_directory(os.path.join(HERE, 'static'), name, max_age=300)

    @app.get('/healthz')
    def healthz():
        return 'ok ' + __build__     # the installer checks the running build is the one it installed

    @app.get('/login')
    def login_page():
        if auth_mode != 'local':
            return redirect('/')
        return page('login.html')

    @app.post('/api/login')
    def login():
        if auth_mode != 'local':
            abort(404)
        b = body()
        name, password = b.get('user'), b.get('password')
        name = name.strip()[:64] if isinstance(name, str) else ''
        ok, msg = admins.login(name, password[:1024] if isinstance(password, str) else '', request.remote_addr)
        if not ok:
            if admins.wrong(msg):       # a locked-out try costs nothing: no wait, and no line in the audit log
                time.sleep(0.5)
                audit(name, 'sign-in failed', {'from': request.remote_addr})
            return jsonify({'errors': [msg]}), 401
        sid = secrets.token_urlsafe(32)
        with sessions_lock:
            now = time.time()
            for k in [k for k, v in sessions.items() if now - v['at'] >= SESSION_HOURS * 3600]:
                del sessions[k]
            sessions[sid] = {'user': name, 'at': now}
        session.clear()
        session.permanent = True
        session['sid'] = sid
        audit(name, 'signed in', {'from': request.remote_addr})
        return jsonify({'ok': True})

    @app.post('/api/logout')
    def logout():
        sid = session.get('sid')
        with sessions_lock:
            sessions.pop(sid if isinstance(sid, str) else '', None)
        session.clear()
        return jsonify({'ok': True})

    @app.get('/api/admins')
    def admins_list():
        if auth_mode != 'local':
            abort(404)
        return jsonify(admins.names())

    @app.post('/api/admins')
    def admins_add():
        if auth_mode != 'local':
            abort(404)
        need_maintenance()
        b = body()
        admins.add((b.get('user') or '').strip(), b.get('password') or '')
        audit(user(), 'admin added', {'name': b.get('user')})
        return jsonify(admins.names())

    @app.post('/api/admins/password')
    def admins_password():
        if auth_mode != 'local':
            abort(404)
        b = body()
        admins.set_password(user(), b.get('password') or '')
        audit(user(), 'password changed')
        _end_sessions(user(), keep=session.get('sid'))      # every other browser signed in with this account
        return jsonify({'ok': True})

    @app.delete('/api/admins/<name>')
    def admins_remove(name):
        if auth_mode != 'local':
            abort(404)
        need_maintenance()
        if name == user():
            raise Refused('You cannot remove yourself.')
        if not admins.remove(name):
            raise Refused('The last admin cannot be removed.')
        audit(user(), 'admin removed', {'name': name})
        _end_sessions(name)
        return jsonify(admins.names())

    # ---------------- boot / status ----------------

    @app.get('/api/boot')
    def boot():
        info = db.info()
        return jsonify({'version': __version__, 'build': __build__, 'user': user(), 'auth': auth_mode, 'maintenance': store.maintenance(),
                        'settings': store.settings(), 'db': {k: info.get(k) for k in ('ok', 'host', 'port', 'dbname', 'version', 'error')},
                        'caps': {'api': tak.can_api, 'control': tak.ctl_enabled, 'swap': db.can_swap(),
                                 'directory': directory.mode, 'uafWritable': directory.uaf_writable},
                        'busy': jobs.current and {'id': jobs.current['id'], 'title': jobs.current['title']}})

    @app.post('/api/maintenance')
    def maintenance():
        b = body()
        mins = int(b.get('minutes') or store.settings()['maintenanceMinutes'])
        mins = max(5, min(240, mins))
        m = store.set_maintenance(bool(b.get('on')), user(), mins)
        audit(user(), 'maintenance mode %s' % ('on for %d min' % mins if m['on'] else 'off'))
        return jsonify(m)

    @app.get('/api/dashboard')
    def dashboard():
        return jsonify(inv.dashboard())

    # ---------------- jobs ----------------

    @app.get('/api/jobs')
    def jobs_list():
        return jsonify(jobs.list())

    @app.get('/api/jobs/<jid>')
    def job_get(jid):
        j = jobs.get(jid)
        if not j:
            abort(404)
        return jsonify(j)

    # ---------------- backups ----------------

    @app.get('/api/backups')
    def backups_list():
        copies = []
        try:
            copies = backups.copies()
        except (DbError, psycopg.Error):
            pass
        return jsonify({'backups': backups.list(), 'disk': backups.disk(), 'copies': copies, 'restore': store.cache('restore'),
                        'schedule': store.settings()['schedule'], 'retention': store.settings()['retention'],
                        'canSwap': db.can_swap()})

    @app.post('/api/backups')
    def backups_make():
        b = body()
        label = (b.get('label') or '').strip()[:120]
        u = user()
        jid = jobs.start('backup', 'Backup' + (': ' + label if label else ''), u,
                         lambda job: backups.create(job, u, label, 'manual', bool(b.get('verify'))))
        return jsonify({'job': jid})

    @app.post('/api/backups/<bid>/verify')
    def backups_verify(bid):
        backups._dir(bid)
        jid = jobs.start('verify', 'Test restore of backup %s' % bid, user(), lambda job: backups.verify(job, bid))
        return jsonify({'job': jid})

    @app.delete('/api/backups/<bid>')
    def backups_delete(bid):
        need_maintenance()
        m = backups.meta(bid)
        if not m:
            abort(404)
        confirm('DELETE BACKUP', body().get('confirm'))
        good = [x for x in backups.list() if x.get('kind') != 'upload']
        if len(good) == 1 and good[0]['id'] == bid:
            raise Refused('That is the only backup of this database. Make another one before removing it.')
        backups.delete(bid)
        audit(user(), 'backup deleted', {'backup': bid, 'label': m.get('label')})
        return jsonify({'ok': True})

    @app.patch('/api/backups/<bid>')
    def backups_label(bid):
        m = backups.meta(bid)
        if not m:
            abort(404)
        m['label'] = (body().get('label') or '').strip()[:120]
        backups.save_meta(bid, m)
        return jsonify(m)

    @app.get('/api/backups/<bid>/download')
    def backups_download(bid):
        m = backups.meta(bid)
        if not m:
            abort(404)
        audit(user(), 'backup downloaded', {'backup': bid})
        name = 'TDBM-%s-%s.tar' % (re.sub(r'[^A-Za-z0-9_-]', '', str(m.get('dbname') or 'cot'))[:40] or 'cot', bid[1:])
        return Response(stream_with_context(backups.tar_stream(bid)), mimetype='application/x-tar',
                        headers={'Content-Disposition': 'attachment; filename="%s"' % name})

    @app.post('/api/backups/upload')
    def backups_upload():
        need_maintenance()
        f = request.files.get('file')
        if not f:
            raise Refused('Choose a file.')
        fd, tmp = tempfile.mkstemp(dir=store.path('uploads'))
        os.close(fd)
        try:
            f.save(tmp)
            m = backups.upload(tmp, f.filename or 'upload', user())
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        audit(user(), 'backup uploaded', {'backup': m['id'], 'file': f.filename})
        return jsonify(m)

    @app.post('/api/backups/<bid>/restore')
    def backups_restore(bid):
        need_maintenance()
        b = body()
        if not backups.meta(bid):
            abort(404)
        test = b.get('mode') == 'test'
        if not test:
            confirm('RESTORE', b.get('confirm'))
        restart = bool(b.get('restart', store.settings()['restartTak']))
        u = user()
        jid = jobs.start('restore', ('Test restore' if test else 'RESTORE') + ' of backup %s' % bid, u,
                         lambda job: backups.restore(job, bid, u, test_only=test, restart=restart))
        audit(u, 'restore started', {'backup': bid, 'test': test, 'job': jid})
        return jsonify({'job': jid})

    @app.post('/api/restore/rollback')
    def restore_rollback():
        need_maintenance()
        confirm('ROLL BACK', body().get('confirm'))
        u = user()
        jid = jobs.start('rollback', 'Roll back the last restore', u, lambda job: backups.rollback(job, u))
        return jsonify({'job': jid})

    @app.delete('/api/copies/<name>')
    def copies_drop(name):
        need_maintenance()
        confirm('REMOVE', body().get('confirm'))
        st = store.cache('restore') or {}
        u = user()

        def run(job):
            backups.drop_copy(name, job)
            if st.get('old') == name:
                st['old'] = None
                store.cache('restore', st)
        jid = jobs.start('drop', 'Remove database copy %s' % name, u, run)
        return jsonify({'job': jid})

    # ---------------- settings ----------------

    @app.get('/api/settings')
    def settings_get():
        return jsonify(store.settings())

    @app.put('/api/settings')
    def settings_put():
        need_maintenance()
        old = store.settings()
        s = store.save_settings(body())
        audit(user(), 'settings changed', {k: s[k] for k in s if s[k] != old.get(k)})
        return jsonify(s)

    # ---------------- cleanup ----------------

    @app.post('/api/cleanup/<name>/preview')
    def cleanup_preview(name):
        r = cleanup.preview(db, store, name, body())
        tok = secrets.token_urlsafe(12)
        previews[tok] = {'name': name, 'params': r['params'], 'counts': r['counts'], 'total': r['total'], 'time': time.time(),
                         'user': user(), 'undoBytes': r['undoBytes']}
        for k in [k for k, v in previews.items() if time.time() - v['time'] > 1800]:
            previews.pop(k, None)
        r['token'] = tok
        r['confirm'] = ('DELETE %d' % r['total']) if r['total'] >= CONFIRM_AT else None
        dd = backups.db_disk()
        r['dbFree'] = dd and dd['free']
        r['undoFits'] = dd is None or r['undoBytes'] < dd['free'] * 0.5
        return jsonify(r)

    @app.post('/api/cleanup/<name>/apply')
    def cleanup_apply(name):
        need_maintenance()
        b = body()
        pv = previews.get(b.get('token') or '')
        if not pv or pv['name'] != name:
            raise Refused('Preview it again first (previews are kept for 30 minutes).')
        if pv['total'] >= CONFIRM_AT:
            confirm('DELETE %d' % pv['total'], b.get('confirm'))
        u = user()
        if name == 'missions' and tak.can_api:
            return jsonify(_delete_missions(pv['params'], u))
        keep = not b.get('noUndo')
        dd = backups.db_disk()
        if keep and dd and pv.get('undoBytes', 0) > dd['free'] * 0.5:
            raise Refused('The undo copy (%s) would use more than half of the free disk on the database server (%s free). '
                          'Remove fewer rows at a time, or remove without an undo copy after a tested backup.'
                          % (_h(pv['undoBytes']), _h(dd['free'])))
        if not keep:
            last = backups.last_good()
            if not last or _age(last.get('created')) > 86400 or not (last.get('verified') or {}).get('ok'):
                raise Refused('Removing without an undo copy needs a backup from the last 24 hours that passed a test '
                              'restore. Make one on the Backups tab (with "Test-restore it afterwards") first.')
        previews.pop(b.get('token'), None)
        if pv['total'] > 200000:      # big: run it as a job, so no web request has to wait an hour
            jid = jobs.start('cleanup', cleanup.TASKS[name]['title'] + ' (%s rows)' % '{:,}'.format(pv['total']), u,
                             lambda job: _run_cleanup(name, pv, u, keep, job))
            return jsonify({'job': jid})
        return jsonify(_run_cleanup(name, pv, u, keep))

    def _run_cleanup(name, pv, u, keep, job=None):
        t = cleanup.TASKS[name]
        if job:
            job.say('Removing %s rows (%s), %s ...' % ('{:,}'.format(pv['total']), t['title'],
                                                     'keeping an undo copy' if keep else 'no undo copy'))
        ch = Change(db, store, t['title'] + ('' if keep else ' (no undo copy)'), u, kind='cleanup:' + name, keep_undo=keep)
        ch.extra['params'] = pv['params']
        with ch:
            t['plan'](ch, pv['params'])
            _not_more(ch.summary, pv['counts'])
        notes = []
        if name in ('cot', 'chat', 'files', 'logs', 'events') and sum(ch.summary.values()) > 100000:
            notes.append('The freed space is reused for new data. To give it back to the disk, run VACUUM FULL on the table '
                         '(Maintenance tab) in a quiet hour.')
        if not keep:
            notes.append('No undo copy was kept: to get these rows back, restore the backup made before.')
        if name == 'missions':
            notes.append('TAK Server keeps Data Syncs in memory: restart TAK Server so it forgets the deleted ones.')
        audit(u, 'cleanup %s' % name, {'params': pv['params'], 'removed': ch.summary}, ch.id)
        if job:
            job.say('Removed: ' + ', '.join('%s %s' % ('{:,}'.format(n), k) for k, n in ch.summary.items() if n))
        return {'change': ch.id, 'removed': ch.summary, 'notes': notes}

    def _not_more(now_counts, preview_counts):
        for t, n in now_counts.items():
            was = preview_counts.get(t, 0)
            if n > was * 1.1 + 100:
                raise Refused('%s now has %d rows to remove, far more than the %d in the preview. Nothing was changed; '
                              'preview it again.' % (t, n, was))

    def _delete_missions(params, u):
        """TAK Server's own API deletes each mission (its caches and subscribers hear about it);
        TDBM keeps undo copies of the rows first."""
        rows = db.query('SELECT id, name FROM mission WHERE ' + cleanup.missions_where(params)[0], cleanup.missions_where(params)[1])
        ch = Change(db, store, 'Data Syncs (deleted through TAK Server)', u, kind='cleanup:missions')
        ch.extra['params'] = params
        ch.extra['missions'] = [r['name'] for r in rows]
        with ch:
            cleanup.missions_plan(ch, {'mode': 'ids', 'ids': [r['id'] for r in rows]}, copy_only=True)
        failed = []
        for r in rows:
            try:
                tak.delete_mission(r['name'])
            except TakError as e:
                failed.append((r, str(e)))
        notes = []
        if failed:
            ch2 = Change(db, store, 'Data Syncs TAK Server did not delete (removed in the database)', u, kind='cleanup:missions')
            with ch2:
                cleanup.missions_plan(ch2, {'mode': 'ids', 'ids': [r['id'] for r, _ in failed]})
            notes.append('TAK Server refused %d Data Sync(s) (%s); TDBM removed them in the database. Restart TAK Server so it '
                         'forgets them.' % (len(failed), failed[0][1]))
        audit(u, 'Data Syncs deleted', {'dataSyncs': [r['name'] for r in rows], 'viaDb': [r['name'] for r, _ in failed]}, ch.id)
        return {'change': ch.id, 'removed': {'mission': len(rows)}, 'notes': notes}

    # ---------------- history / undo ----------------

    @app.get('/api/changes')
    def changes():
        return jsonify({'changes': store.changes()[:300], 'undoDays': store.settings()['undoDays'],
                        'undo': dict(zip(('size', 'tables'), dbm.undo_size(db)))})

    @app.post('/api/changes/<cid>/undo')
    def change_undo(cid):
        need_maintenance()
        c = store.change(cid)
        if not c:
            abort(404)
        if c.get('state') != 'done':
            raise Refused('This change cannot be undone (%s).' % c.get('state'))
        mine = {s['table'] for s in c.get('steps') or []} | ({'directory'} if (c.get('extra') or {}).get('directory') else set())
        allc = store.changes()                       # newest first
        newer = allc[:next(i for i, x in enumerate(allc) if x['id'] == cid)]
        later = [x for x in newer if x.get('state') == 'done'
                 and mine & ({s['table'] for s in x.get('steps') or []} | ({'directory'} if (x.get('extra') or {}).get('directory') else set()))]
        if later and not body().get('force'):
            return jsonify({'errors': ['Newer changes touched the same data: ' + '; '.join(x['title'] for x in later[:5])
                                       + '. Undo those first (newest first), or undo this one anyway.'], 'later': [x['id'] for x in later]}), 409
        u = user()
        rows = sum(s.get('rows') or 0 for s in c.get('steps') or [])
        if rows > 200000:            # big: as a job
            jid = jobs.start('undo', 'Undo: %s (%s rows)' % (c['title'], '{:,}'.format(rows)), u, lambda job: _do_undo(c, u, job))
            return jsonify({'job': jid})
        return jsonify(_do_undo(c, u))

    def _do_undo(c, u, job=None):
        if job:
            job.say('Putting back what "%s" changed ...' % c['title'])
        restored = dbm.undo(db, c) if c.get('steps') else {}
        notes = _undo_directory(c)
        store.update_change(c['id'], state='undone', undoneBy=u, undoneAt=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
        if any(s['table'] in ('mission', 'groups') for s in c.get('steps') or []):
            notes.append('Restart TAK Server so it reads the restored Data Syncs and groups.')
        audit(u, 'undo', {'change': c['id'], 'title': c['title'], 'restored': restored})
        if job:
            job.say('Put back: ' + ', '.join('%s %s' % ('{:,}'.format(n), k) for k, n in restored.items() if n))
        return {'restored': restored, 'notes': notes}

    def _undo_directory(c):
        notes, names = [], set()
        for a in reversed((c.get('extra') or {}).get('directory') or []):
            t = a['type']
            try:
                if t == 'ak_active':
                    directory.ak_set_active(a['name'], a['was'])
                elif t == 'ak_user_deleted':
                    directory.ak_recreate(a['snap'])
                    notes.append('%s was created again in Authentik with the same groups (a new password must be set if it had one).'
                                 % a['snap']['username'])
                elif t == 'ak_groups':
                    directory.ak_set_groups(a['name'], a['was'])
                elif t == 'uaf_removed':
                    directory.uaf_add_back(a['xml'])
                elif t == 'uaf_groups':
                    directory.uaf_restore_groups(a['snapshot'])
                elif t == 'ak_group_renamed':
                    directory.ak_rename_group(a['new'], a['old'])
                elif t == 'ak_group_deleted':
                    directory.ak_create_group(a['snap']['name'], a['snap'].get('attributes'), a['snap'].get('members') or [])
                elif t == 'ak_members_added':
                    for n in a['users']:
                        try:
                            cur = directory.ak_snapshot(n)
                            directory.ak_set_groups(n, [g[len(access.PREFIX):] for g in cur['groups']
                                                        if g.startswith(access.PREFIX) and g != access.ADMIN_GROUP and
                                                        g != access.PREFIX + a['group']])
                        except DirError:
                            pass
                names.update(a.get('reauth') or [])
            except (DirError, access.AccessError) as e:
                notes.append('Could not undo "%s": %s' % (t, e))
        if names:
            tak.reauth(sorted(names))
        return notes

    @app.post('/api/changes/purge')
    def changes_purge():
        need_maintenance()
        days = int(body().get('days') or 0)
        n = 0
        for c in store.changes():
            if c.get('state') == 'done' and c.get('steps') and _age(c['time']) >= days * 86400:
                dbm.drop_undo(db, c)
                store.update_change(c['id'], state='expired')
                n += 1
        audit(user(), 'undo copies removed', {'olderThanDays': days, 'changes': n})
        return jsonify({'removed': n})

    # ---------------- users ----------------

    @app.get('/api/users')
    def users_list():
        r = inv.users()
        prot = protected_names()
        for u in r['users']:
            if is_protected(u['name']):
                u['protected'] = True
        r['mode'] = directory.mode
        r['protectedNames'] = sorted(prot)
        r['allGroups'] = sorted(directory.groups().keys(), key=str.lower) if directory.mode != 'off' else []
        return jsonify(r)

    @app.post('/api/users/action')
    def users_action():
        need_maintenance()
        b = body()
        act, name, src = b.get('action'), (b.get('name') or '').strip(), b.get('source')
        u = user()
        if is_protected(name):
            raise Refused('%s is protected (Settings > Protected names, infra-TAK accounts, or yourself).' % name)
        if src == 'authentik' and act in ('disable', 'delete'):
            snap = directory.ak_snapshot(name)
            if 'authentik Admins' in snap['groups'] or snap.get('type') in ('service_account', 'internal_service_account'):
                raise Refused('%s is an Authentik admin (can sign in to TDBM and infra-TAK). Change admins in Authentik itself, '
                              'so nobody locks everyone out from here.' % name)
        ch = Change(db, store, '', u, kind='user:' + str(act))
        dirs = ch.extra.setdefault('directory', [])
        if src == 'authentik':
            if act in ('disable', 'enable'):
                was = directory.ak_snapshot(name)['is_active']
                ch.title = '%s %s in Authentik' % ('Disable' if act == 'disable' else 'Enable', name)
                with ch:
                    directory.ak_set_active(name, act == 'enable')
                    dirs.append({'type': 'ak_active', 'name': name, 'was': was, 'reauth': [name]})
            elif act == 'delete':
                confirm('DELETE ' + name, b.get('confirm'))
                ch.title = 'Delete %s from Authentik' % name
                with ch:
                    snap = directory.ak_delete(name)
                    dirs.append({'type': 'ak_user_deleted', 'snap': snap, 'reauth': [name]})
            elif act == 'groups':
                groups = [g for g in b.get('groups') or [] if isinstance(g, str)]
                ch.title = 'Change the groups of %s' % name
                with ch:
                    was = directory.ak_set_groups(name, groups)
                    dirs.append({'type': 'ak_groups', 'name': name, 'was': was, 'reauth': [name]})
            else:
                raise Refused('Not an action.')
            tak.reauth([name])
        elif src == 'file':
            if act == 'delete':
                confirm('DELETE ' + name, b.get('confirm'))
                ch.title = 'Remove %s from UserAuthenticationFile.xml' % name
                with ch:
                    xml = directory.uaf_remove(name)
                    dirs.append({'type': 'uaf_removed', 'xml': xml, 'reauth': [name]})
            elif act == 'groups':
                g = b.get('dirs') or {}
                ch.title = 'Change the groups of %s' % name
                with ch:
                    was = directory.uaf_set_groups(name, {k: v for k, v in g.items() if v in ('both', 'in', 'out')})
                    dirs.append({'type': 'uaf_groups', 'snapshot': {name: was}, 'reauth': [name]})
            else:
                raise Refused('Not an action.')
        elif src == 'device' or act == 'forget':
            uid = (b.get('uid') or '').strip()
            if not uid:
                raise Refused('Which device?')
            ch.title = 'Forget device %s (%s)' % (b.get('callsign') or uid, uid)
            with ch:
                ch.delete('client_endpoint_event', 'client_endpoint_id IN (SELECT id FROM client_endpoint WHERE uid = %s)', [uid])
                ch.delete('client_endpoint', 'uid = %s', [uid])
        else:
            raise Refused('Not an action.')
        audit(u, 'user ' + str(act), {'name': name, 'source': src, 'uid': b.get('uid')}, ch.id)
        return jsonify({'change': ch.id, 'title': ch.title})

    # ---------------- groups ----------------

    @app.get('/api/groups')
    def groups_list():
        r = inv.groups()
        r['mode'] = directory.mode
        r['protected'] = sorted(protected_names())
        return jsonify(r)

    @app.post('/api/groups/scan')
    def groups_scan():
        jid = jobs.start('scan', 'Scan group use', user(), lambda job: _scan(job))
        return jsonify({'job': jid})

    def _scan(job):
        r = inv.group_usage(job)
        job.say('%d groups tag data.' % len(r['usage']))
        return {'groups': len(r['usage'])}

    def recent_refs(bitpos_list):
        """Rows per group: from "Scan group use" when it is under 6 hours old (quick), else counted now (slow on big servers)."""
        scan = store.cache('groupscan') or {}
        if scan.get('time') and _age(scan['time']) < 6 * 3600:
            u = scan.get('usage') or {}
            return {b: dict((u.get(str(b)) or {}).get('rows') or {}) for b in bitpos_list}, scan['time']
        return cleanup.group_refs(db, bitpos_list), None

    @app.post('/api/groups/preview')
    def groups_preview():
        b = body()
        act = b.get('action')
        gs = {g['name']: g for g in db.groups()}
        if act == 'delete':
            names = [n for n in b.get('names') or [] if n in gs]
            refs, scanned = recent_refs([gs[n]['bitpos'] for n in names])
            dg = directory.groups() if directory.mode != 'off' else {}
            out = []
            for n in names:
                r = refs.get(gs[n]['bitpos'], {})
                why = []
                if is_protected(n):
                    why.append('protected')
                if sum(r.values()):
                    why.append('still tags %s rows' % '{:,}'.format(sum(r.values())))
                if n in dg:
                    why.append('still in %s' % ', '.join(dg[n]['sources']))
                out.append({'name': n, 'rows': r, 'ok': not why, 'why': why})
            return jsonify({'groups': out, 'scanned': scanned})
        if act in ('rename', 'merge'):
            src = b.get('src')
            dst = (b.get('dst') or '').strip()
            if src not in gs and act == 'merge':
                raise Refused('No group %s in the database.' % src)
            if is_protected(src):
                raise Refused('%s is protected.' % src)
            if act == 'rename':
                if dst in gs:
                    raise Refused('%s already exists in the database: use Merge.' % dst)
                members = []
                if directory.has_ak:
                    members = directory.ak_members(src)
                elif directory.has_uaf:
                    members = [e['name'] for e in directory.uaf_entries() if src in e['groups']]
                return jsonify({'src': src, 'dst': dst, 'members': members, 'inDb': src in gs})
            if dst not in gs:
                raise Refused('No group %s in the database to merge into.' % dst)
            refs, scanned = recent_refs([gs[src]['bitpos']])
            return jsonify({'src': src, 'dst': dst, 'rows': refs.get(gs[src]['bitpos'], {}), 'scanned': scanned,
                            'members': directory.ak_members(src) if directory.has_ak else
                            [e['name'] for e in directory.uaf_entries() if src in e['groups']] if directory.has_uaf else [],
                            'undoBytesPerRow': 4200})
        raise Refused('Not an action.')

    @app.post('/api/groups/apply')
    def groups_apply():
        need_maintenance()
        b = body()
        act = b.get('action')
        u = user()
        gs = {g['name']: g for g in db.groups()}
        notes = []
        if act == 'delete':
            names = [n for n in b.get('names') or [] if n in gs and not is_protected(n)]
            confirm('DELETE %d GROUPS' % len(names), b.get('confirm'))
            if not names:
                raise Refused('Nothing to remove.')

            def run(job):
                job.say('Fresh check that nothing uses: ' + ', '.join(names))
                refs = cleanup.group_refs(db, [gs[n]['bitpos'] for n in names])
                dg = directory.groups() if directory.mode != 'off' else {}
                bad = [n for n in names if sum(refs.get(gs[n]['bitpos'], {}).values()) or n in dg]
                if bad:
                    raise JobError('Still in use, not removed: %s. Nothing was changed.' % ', '.join(bad))
                ch = Change(db, store, 'Remove unused groups: ' + ', '.join(names), u, kind='groups:delete')
                with ch:
                    cleanup.delete_groups_plan(ch, names)
                audit(u, 'groups delete', {'detail': {'names': names}, 'changed': ch.summary}, ch.id)
                return {'change': ch.id, 'changed': ch.summary, 'notes': ['Restart TAK Server so it forgets these groups.']}
            return jsonify({'job': jobs.start('groups', 'Remove unused groups', u, run)})
        elif act == 'rename':
            src, dst = b.get('src'), (b.get('dst') or '').strip()
            if is_protected(src):
                raise Refused('%s is protected.' % src)
            if not dst or not re.match(r'^[^<>&"\x00-\x1f]{1,100}$', dst) or dst.startswith(access.PREFIX):
                raise Refused('Not a usable group name (give it without tak_).')
            if dst in gs:
                raise Refused('%s already exists: use Merge.' % dst)
            confirm('RENAME', b.get('confirm'))
            ch = Change(db, store, 'Rename group %s to %s' % (src, dst), u, kind='groups:rename')
            dirs = ch.extra.setdefault('directory', [])
            with ch:
                if src in gs:
                    cleanup.rename_group_plan(ch, src, dst)
                members = []
                if directory.has_ak and src in directory.groups():
                    members = directory.ak_members(src)
                    directory.ak_rename_group(src, dst)
                    dirs.append({'type': 'ak_group_renamed', 'old': src, 'new': dst, 'reauth': members})
                elif directory.has_uaf:
                    snap = directory.uaf_rename_group(src, dst)
                    members = list(snap)
                    if snap:
                        dirs.append({'type': 'uaf_groups', 'snapshot': snap, 'reauth': members})
            tak.reauth(members)
            notes.append('Data tagged with %s is now under %s. Restart TAK Server so its group cache picks up the new name.' % (src, dst))
        elif act == 'merge':
            src, dst = b.get('src'), (b.get('dst') or '').strip()
            if src not in gs or dst not in gs or src == dst:
                raise Refused('Pick two different groups that are in the database.')
            if is_protected(src):
                raise Refused('%s is protected.' % src)
            confirm('MERGE', b.get('confirm'))
            tables = [t for t in dbm.GROUP_TABLES if t in (b.get('tables') or dbm.GROUP_TABLES)]
            opts = {'move': bool(b.get('moveMembers')), 'remove': bool(b.get('removeSource'))}
            # every table is read once, so on a big server this takes minutes: always a job
            jid = jobs.start('merge', 'Merge group %s into %s' % (src, dst), u,
                             lambda job: _merge(job, src, dst, gs[src]['bitpos'], gs[dst]['bitpos'], tables, opts, u, b))
            return jsonify({'job': jid})
        else:
            raise Refused('Not an action.')
        audit(u, 'groups ' + act, {'detail': {k: b.get(k) for k in ('names', 'src', 'dst', 'moveMembers', 'removeSource', 'tables')},
                                    'changed': ch.summary}, ch.id)
        return jsonify({'change': ch.id, 'changed': ch.summary, 'notes': notes})

    def _merge(job, src, dst, sbit, dbit, tables, opts, u, b):
        job.say('Giving everything tagged %s the group %s as well (tables: %s) ...' % (src, dst, ', '.join(tables)))
        ch = Change(db, store, 'Merge group %s into %s' % (src, dst), u, kind='groups:merge')
        dirs = ch.extra.setdefault('directory', [])
        with ch:
            cleanup.merge_groups_plan(ch, sbit, dbit, tables)
            if opts['move']:
                if directory.has_ak and src in directory.groups():
                    added = directory.ak_move_members(src, dst)
                    dirs.append({'type': 'ak_members_added', 'group': dst, 'users': added, 'reauth': added})
                elif directory.has_uaf:
                    snap = directory.uaf_rename_group(src, dst, merge=True)
                    if snap:
                        dirs.append({'type': 'uaf_groups', 'snapshot': snap, 'reauth': list(snap)})
            if opts['remove'] and directory.has_ak and src in directory.groups():
                snap = directory.ak_delete_group(src)
                dirs.append({'type': 'ak_group_deleted', 'snap': snap, 'reauth': snap['members']})
        names = set()
        for a in dirs:
            names.update(a.get('reauth') or [])
        tak.reauth(sorted(names))
        job.say('Changed: ' + (', '.join('%s %s' % ('{:,}'.format(n), k) for k, n in ch.summary.items() if n) or 'no rows'))
        audit(u, 'groups merge', {'detail': {k: b.get(k) for k in ('src', 'dst', 'moveMembers', 'removeSource', 'tables')},
                                  'changed': ch.summary}, ch.id)
        return {'change': ch.id, 'changed': ch.summary,
                'notes': ['Everything tagged %s is now also in %s. Restart TAK Server if devices do not see it within a minute.' % (src, dst)]}

    # ---------------- missions ----------------

    @app.get('/api/missions')
    def missions_list():
        return jsonify({'missions': inv.missions(), 'api': tak.can_api})

    @app.get('/api/missions/<int:mid>')
    def mission_get(mid):
        m = inv.mission(mid)
        if not m:
            abort(404)
        return jsonify(m)

    @app.get('/api/missions/<int:mid>/archive')
    def mission_archive(mid):
        m = db.one('SELECT name FROM mission WHERE id = %s', (mid,))
        if not m:
            abort(404)
        data = tak.mission_archive(m['name'])
        audit(user(), 'Data Sync exported', {'dataSync': m['name']})
        fn = re.sub(r'[^A-Za-z0-9 ._-]', '_', m['name'])[:80] or 'mission'
        return Response(data, mimetype='application/zip', headers={'Content-Disposition': 'attachment; filename="%s.zip"' % fn})

    @app.post('/api/missions/<int:mid>/edit')
    def mission_edit(mid):
        need_maintenance()
        b = body()
        m = db.one('SELECT name FROM mission WHERE id = %s', (mid,))
        if not m:
            abort(404)
        u = user()
        if 'creatoruid' in b:
            v = (b.get('creatoruid') or '').strip()
            if not v or len(v) > 255:
                raise Refused('Give the new owner\'s device UID.')
            ch = Change(db, store, 'Data Sync %s: new owner %s' % (m['name'], v), u, kind='mission:owner')
            with ch:
                ch.update('mission', 'creatoruid = %s', 'id = %s', [mid], [v], cols=['creatoruid'])
        elif 'expiration' in b:
            days = b.get('expiration')
            v = -1 if days in (None, '', 'never') else int(time.time() + _days(days) * 86400)
            ch = Change(db, store, 'Data Sync %s: %s' % (m['name'], 'never expires' if v < 0 else 'expires in %s days' % days),
                        u, kind='mission:expiration')
            with ch:
                ch.update('mission', 'expiration = %s', 'id = %s', [mid], [v], cols=['expiration'])
        else:
            raise Refused('Nothing to change.')
        audit(u, 'Data Sync edited', {'dataSync': m['name'], 'change': {k: b[k] for k in b}}, ch.id)
        return jsonify({'change': ch.id, 'notes': ['Restart TAK Server (or wait for its cache) for devices to see the change.']})

    # ---------------- Data packages (resource table) ----------------

    @app.get('/api/files')
    def files_list():
        return jsonify(inv.files(request.args.get('q', '').strip()[:100]))

    @app.get('/api/files/<int:rid>/download')
    def files_download(rid):
        r = inv.file_data(rid)
        if not r:
            abort(404)
        audit(user(), 'file downloaded', {'id': rid, 'name': r['name']})
        fn = re.sub(r'[^A-Za-z0-9 ._-]', '_', r['filename'] or r['name'] or 'file')[:120]
        return Response(bytes(r['data'] or b''), mimetype='application/octet-stream',
                        headers={'Content-Disposition': 'attachment; filename="%s"' % fn})

    @app.post('/api/files/expire')
    def files_expire():
        need_maintenance()
        b = body()
        ids = [int(i) for i in b.get('ids') or []][:5000]
        if not ids:
            raise Refused('Select files first.')
        days = b.get('days')
        v = -1 if days in (None, '', 'never') else int(time.time() + _days(days) * 86400)
        ch = Change(db, store, 'Set expiration of %d data packages' % len(ids), user(), kind='files:expiration')
        with ch:
            ch.update('resource', 'expiration = %s', 'id = ANY(%s)', [ids], [v], cols=['expiration'])
        audit(user(), 'files expiration', {'ids': ids, 'days': days}, ch.id)
        return jsonify({'change': ch.id})

    # ---------------- CoT ----------------

    @app.get('/api/cot/summary')
    def cot_summary():
        days = request.args.get('days')
        return jsonify({'types': inv.cot_types(int(days) if days and days.isdigit() else None), 'months': inv.cot_by_month()})

    @app.get('/api/cot/uids')
    def cot_uids():
        return jsonify(inv.cot_uids())

    @app.get('/api/cot/export')
    def cot_export():
        a = request.args
        rows = inv.cot_export(uid=a.get('uid') or None, callsign=a.get('callsign') or None, start=a.get('start') or None,
                              end=a.get('end') or None, types=a.get('type') or None)
        audit(user(), 'CoT exported', {k: a.get(k) for k in ('uid', 'callsign', 'start', 'end', 'type', 'format')})
        stamp = time.strftime('%Y%m%d-%H%M%S')
        if a.get('format') == 'kml':
            return Response(_kml(rows), mimetype='application/vnd.google-earth.kml+xml',
                            headers={'Content-Disposition': 'attachment; filename="cot-%s.kml"' % stamp})
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(['uid', 'callsign', 'cot_type', 'servertime', 'time', 'lat', 'lon', 'hae'])
        for r in rows:
            w.writerow([_cell(r['uid']), _cell(r['callsign'] or ''), _cell(r['cot_type']), r['servertime'], r['time'], r['lat'], r['lon'], r['hae']])
        return Response(out.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename="cot-%s.csv"' % stamp})

    # ---------------- maintenance ----------------

    @app.get('/api/activity')
    def activity():
        return jsonify({'queries': maint.activity(db), 'locks': maint.locks(db), 'tables': db.tables(),
                        'invalid': maint.invalid_indexes(db)})

    @app.post('/api/activity/<int:pid>/<how>')
    def activity_signal(pid, how):
        need_maintenance()
        if how not in ('cancel', 'terminate'):
            abort(404)
        ok = maint.signal(db, pid, how)
        audit(user(), 'query %s' % how, {'pid': pid, 'ok': ok})
        return jsonify({'ok': ok})

    @app.post('/api/vacuum')
    def vacuum():
        need_maintenance()
        b = body()
        table = b.get('table') or None
        if table and table not in {t['name'] for t in db.tables()}:
            raise Refused('No such table.')
        full = bool(b.get('full'))
        if full:
            confirm('VACUUM FULL', b.get('confirm'))
        jid = jobs.start('vacuum', 'VACUUM%s %s' % (' FULL' if full else '', table or 'all tables'), user(),
                         lambda job: maint.vacuum(job, db, table, full, True))
        return jsonify({'job': jid})

    @app.post('/api/reindex')
    def reindex():
        need_maintenance()
        table = body().get('table')
        if table not in {t['name'] for t in db.tables()}:
            raise Refused('No such table.')
        jid = jobs.start('reindex', 'REINDEX %s' % table, user(), lambda job: maint.reindex(job, db, table))
        return jsonify({'job': jid})

    @app.post('/api/tak/<action>')
    def tak_control(action):
        if action not in ('restart', 'stop', 'start'):
            abort(404)
        need_maintenance()
        if action == 'stop':
            confirm('STOP TAK', body().get('confirm'))

        def run(job):
            job.say('Asking the host to %s TAK Server ...' % action)
            out = tak.control(action)
            if out:
                job.say(out)
            if action != 'stop':
                job.say('Waiting for TAK Server to answer ...')
                job.say('TAK Server is up.' if tak.wait_up(say=job.say) else 'TAK Server did not answer within 7 minutes.')
        jid = jobs.start('tak', '%s TAK Server' % action.capitalize(), user(), run)
        return jsonify({'job': jid})

    # ---------------- Fix-It ----------------

    @app.get('/api/fixit')
    def fixit():
        return jsonify(maint.fixit(db, tak, inv, directory, store, backups))

    @app.post('/api/fixit/access')
    def fixit_access():
        b = body()
        return jsonify(maint.access_check(db, directory, inv, (b.get('user') or '').strip(), (b.get('mission') or '').strip() or None))

    # ---------------- SQL console ----------------

    @app.get('/api/sql/saved')
    def sql_saved():
        return jsonify([{'name': n, 'sql': s} for n, s in maint.SAVED])

    @app.post('/api/sql/run')
    def sql_run():
        b = body()
        write = bool(b.get('write'))
        if write:
            need_maintenance()
            last = backups.last_good()
            if not last or _age(last.get('created')) > 86400:
                raise Refused('Expert changes need a backup from the last 24 hours (there is no undo for the console). '
                              'Make one on the Backups tab first.')
        r = console.run(b.get('sql'), write, user())
        audit(user(), 'sql %s' % ('write (open)' if r.get('write') else 'read'), {'sql': (b.get('sql') or '')[:2000],
                                                                                  'rows': r.get('rowcount')})
        return jsonify(r)

    @app.post('/api/sql/finish')
    def sql_finish():
        b = body()
        commit = bool(b.get('commit'))
        if commit:
            need_maintenance()
            confirm('COMMIT', b.get('confirm'))
        p = console.finish(b.get('token'), user(), commit)
        audit(user(), 'sql %s' % ('COMMIT' if commit else 'rollback'), {'sql': p['sql'][:2000], 'rows': p['rowcount']})
        return jsonify({'ok': True, 'committed': commit})

    # ---------------- audit ----------------

    @app.get('/api/audit')
    def audit_list():
        return jsonify(store.audit_lines(1000, request.args.get('q', '')[:100]))

    @app.get('/api/audit.csv')
    def audit_csv():
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(['time', 'user', 'action', 'change', 'detail'])
        for r in store.audit_lines(100000):
            w.writerow([r['time'], _cell(r['user']), r['action'], r.get('change', ''), json.dumps(r.get('detail') or {}, default=str)])
        return Response(out.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename="tdbm-audit.csv"'})

    return app


class _Json(DefaultJSONProvider):
    """Times go out as ISO 8601 (UTC), not as HTTP dates."""
    @staticmethod
    def default(o):
        if isinstance(o, datetime.datetime):
            if o.tzinfo is None:
                o = o.replace(tzinfo=datetime.timezone.utc)
            return o.astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        if isinstance(o, (datetime.date, decimal.Decimal, uuid.UUID)):
            return float(o) if isinstance(o, decimal.Decimal) else str(o)
        if isinstance(o, (bytes, memoryview)):
            return '<%d bytes>' % len(bytes(o))
        return DefaultJSONProvider.default(o)


def _cell(v):
    """Text for a .csv cell. Callsigns come from any TAK user's device, and a spreadsheet runs text that starts like a
    formula, so that gets a ' in front."""
    return "'" + v if isinstance(v, str) and v[:1] in ('=', '+', '-', '@', '\t', '\r') else v


def _h(n):
    n = float(n or 0)
    for u in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or u == 'TB':
            return ('%d %s' % (n, u)) if u == 'B' else ('%.1f %s' % (n, u))
        n /= 1024


def _days(v):
    try:
        d = int(v)
    except (TypeError, ValueError):
        raise Refused('Give a number of days.')
    if not 1 <= d <= 3650:
        raise Refused('Days must be 1-3650 (an expiration in the past makes TAK Server delete it right away).')
    return d


def _age(iso):
    import calendar
    try:
        return time.time() - calendar.timegm(time.strptime(iso, '%Y-%m-%dT%H:%M:%SZ'))
    except (TypeError, ValueError):
        return 1e12


def _kml(rows):
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<kml xmlns="http://www.opengis.net/kml/2.2"><Document><name>TAK CoT export</name>']
    cur, pts = None, []

    def flush():
        if cur and pts:
            name = escape(cur[1] or cur[0])
            out.append('<Placemark><name>%s</name><description>%s</description><LineString><tessellate>1</tessellate>'
                       '<coordinates>%s</coordinates></LineString></Placemark>' % (name, escape(cur[0]), ' '.join(pts)))
            r = last[0]
            out.append('<Placemark><name>%s</name><TimeStamp><when>%s</when></TimeStamp><Point><coordinates>%s,%s</coordinates>'
                       '</Point></Placemark>' % (name, escape(str(r['servertime'])), r['lon'], r['lat']))
    last = [None]
    for r in rows:
        if r['lat'] is None or r['lon'] is None:
            continue
        if cur is None or cur[0] != r['uid']:
            flush()
            cur, pts = (r['uid'], r['callsign']), []
        pts.append('%s,%s,%s' % (r['lon'], r['lat'], r['hae'] or 0))
        last[0] = r
    flush()
    out.append('</Document></kml>')
    return '\n'.join(out)
