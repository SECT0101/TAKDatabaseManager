# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cleanup jobs. Each one has
    check(params)   -> cleaned params, or ValueError with what is wrong
    plan(ch, p)     -> the deletes, in order (rows that point at others first)
    sample(db, p)   -> a few of the rows it would remove, for the preview
Preview runs plan() in a transaction that is always rolled back (it only counts).
Apply runs it for real inside db.Change, which keeps an undo copy of every row.
"""

from .db import Change, GROUP_TABLES, bits_of


def _days(p, key='days', lo=1, hi=36500, default=None):
    v = p.get(key, default)
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise ValueError('Give the number of days.')
    if not lo <= v <= hi:
        raise ValueError('Days must be %d-%d.' % (lo, hi))
    return v


def _text(p, key, maxlen=200):
    v = (p.get(key) or '').strip()
    if len(v) > maxlen:
        raise ValueError('%s is too long.' % key)
    return v


# ---------------- CoT ----------------

LATEST = """WITH RECURSIVE u AS (
        SELECT min(uid) AS uid FROM cot_router
        UNION ALL
        SELECT (SELECT min(uid) FROM cot_router WHERE uid > u.uid) FROM u WHERE u.uid IS NOT NULL)
    SELECT (SELECT id FROM cot_router c WHERE c.uid = u.uid ORDER BY servertime DESC, id DESC LIMIT 1) AS id
    FROM u WHERE u.uid IS NOT NULL"""     # newest row of each UID by walking the uid index (fast on big tables)


def cot_where(p, latest_table=None):
    w, a = ['servertime < now() - make_interval(days => %s)'], [p['days']]
    if p.get('type'):
        w.append('cot_type LIKE %s')
        a.append(p['type'].replace('%', '').replace('_', r'\_') + '%')
    if p.get('uid'):
        w.append('uid = %s')
        a.append(p['uid'])
    if p.get('keepLatest'):
        w.append('id NOT IN (SELECT id FROM %s WHERE id IS NOT NULL)' % (latest_table or '(' + LATEST + ') l'))
    return ' AND '.join(w), a


def cot_check(p):
    out = {'days': _days(p), 'type': _text(p, 'type', 60), 'uid': _text(p, 'uid', 120), 'keepLatest': bool(p.get('keepLatest'))}
    return out


def cot_plan(ch, p):
    """The rows to remove are listed once in a temporary table, so the four deletes do not each search again."""
    if p.get('keepLatest'):
        ch.cur.execute('CREATE TEMP TABLE tdbm_cot_latest ON COMMIT DROP AS ' + LATEST)
    w, a = cot_where(p, 'tdbm_cot_latest' if p.get('keepLatest') else None)
    ch.cur.execute('CREATE TEMP TABLE tdbm_cot_ids ON COMMIT DROP AS SELECT id FROM cot_router WHERE ' + w, a)
    ch.cur.execute('ANALYZE tdbm_cot_ids')
    sub = 'SELECT id FROM tdbm_cot_ids'
    ch.delete('cot_thumbnail', 'cot_id IN (%s) OR cot_image_id IN (SELECT id FROM cot_image WHERE cot_id IN (%s))' % (sub, sub))
    ch.delete('cot_image', 'cot_id IN (%s)' % sub)
    ch.delete('cot_link', 'containing_event IN (%s)' % sub)
    ch.delete('cot_router', 'id IN (%s)' % sub)


def cot_sample(db, p):
    w, a = cot_where(p)
    return db.query("SELECT id, uid, cot_type, servertime, substring(detail from 'callsign=\"([^\"]*)\"') AS callsign "
                    "FROM cot_router WHERE " + w + " ORDER BY servertime LIMIT 15", a)


def chat_plan(ch, p):
    ch.delete('cot_router_chat', 'servertime < now() - make_interval(days => %s)', [p['days']])


def chat_sample(db, p):
    return db.query("SELECT id, uid, servertime, substring(detail from 'senderCallsign=\"([^\"]*)\"') AS sender FROM cot_router_chat "
                    "WHERE servertime < now() - make_interval(days => %s) ORDER BY servertime LIMIT 15", [p['days']])


# ---------------- devices ----------------

def events_plan(ch, p):
    ch.delete('client_endpoint_event', 'created_ts < now() - make_interval(days => %s)', [p['days']])


def events_sample(db, p):
    return db.query("""SELECT e.callsign, v.created_ts, t.event_name AS event, v.client_version FROM client_endpoint_event v
        JOIN client_endpoint e ON e.id = v.client_endpoint_id LEFT JOIN connection_event_type t ON t.id = v.connection_event_type_id
        WHERE v.created_ts < now() - make_interval(days => %s) ORDER BY v.created_ts LIMIT 15""", [p['days']])


STALE_EP = ("id NOT IN (SELECT client_endpoint_id FROM client_endpoint_event WHERE created_ts >= now() - make_interval(days => %s) "
            "AND client_endpoint_id IS NOT NULL)")


def endpoints_plan(ch, p):
    ch.delete('client_endpoint_event', 'client_endpoint_id IN (SELECT id FROM client_endpoint WHERE ' + STALE_EP + ')', [p['days']])
    ch.delete('client_endpoint', STALE_EP, [p['days']])


def endpoints_sample(db, p):
    return db.query("""SELECT e.callsign, e.username, e.uid, (SELECT max(created_ts) FROM client_endpoint_event v WHERE v.client_endpoint_id = e.id) AS last_seen
        FROM client_endpoint e WHERE """ + STALE_EP.replace('id NOT IN', 'e.id NOT IN') + " ORDER BY 4 NULLS FIRST LIMIT 15", [p['days']])


# ---------------- logs ----------------

def logs_plan(ch, p):
    ch.delete('error_logs', 'time < now() - make_interval(days => %s)', [p['days']])


def logs_sample(db, p):
    return db.query("SELECT callsign, time, filename, platform, octet_length(contents) AS size FROM error_logs "
                    "WHERE time < now() - make_interval(days => %s) ORDER BY time LIMIT 15", [p['days']])


# ---------------- Data packages (resource table) ----------------

NOT_IN_MISSION = 'hash NOT IN (SELECT resource_hash FROM mission_resource WHERE resource_hash IS NOT NULL)'


def files_where(p):
    w, a = [], []
    if p['mode'] == 'expired':
        w.append('expiration > 0 AND expiration < extract(epoch FROM now())')
    elif p['mode'] == 'old':
        w.append('submissiontime < now() - make_interval(days => %s)')
        a.append(p['days'])
    elif p['mode'] == 'duplicates':
        w.append('hash IS NOT NULL AND id NOT IN (SELECT DISTINCT ON (hash) id FROM resource WHERE hash IS NOT NULL '
                 'ORDER BY hash, submissiontime DESC, id DESC)')
    elif p['mode'] == 'ids':
        w.append('id = ANY(%s)')
        a.append(p['ids'])
    if p.get('minMB'):
        w.append('octet_length(data) >= %s')
        a.append(int(p['minMB'] * 1024 * 1024))
    if p['skipMissions'] and p['mode'] != 'duplicates':
        w.append(NOT_IN_MISSION)
    return ' AND '.join(w), a


def files_check(p):
    mode = p.get('mode')
    if mode not in ('expired', 'old', 'duplicates', 'ids'):
        raise ValueError('Pick which files to remove.')
    out = {'mode': mode, 'skipMissions': p.get('skipMissions', True) is not False}
    if mode == 'old':
        out['days'] = _days(p)
    if mode == 'ids':
        try:
            out['ids'] = [int(i) for i in p.get('ids') or []][:5000]
        except (TypeError, ValueError):
            raise ValueError('Not a list of files.')
        if not out['ids']:
            raise ValueError('Select files first.')
    try:
        out['minMB'] = float(p.get('minMB') or 0)
    except (TypeError, ValueError):
        raise ValueError('Size is a number of MB.')
    return out


def files_plan(ch, p):
    w, a = files_where(p)
    ch.delete('resource', w, a)


def files_sample(db, p):
    w, a = files_where(p)
    return db.query("SELECT id, name, filename, octet_length(data) AS size, submitter, submissiontime FROM resource WHERE "
                    + w + " ORDER BY submissiontime LIMIT 15", a)


# ---------------- certificates ----------------

CERT_W = 'expiration_date < now() - make_interval(days => %s)'


def certs_plan(ch, p):
    # revoked but not yet expired certificates are never removed: TAK Server checks them
    ch.delete('certificate_private_key', 'certificate_id IN (SELECT id FROM certificate WHERE ' + CERT_W + ')', [p['days']])
    ch.delete('certificate', CERT_W, [p['days']])


def certs_sample(db, p):
    return db.query("SELECT subject_dn, client_uid, issuance_date, expiration_date, revocation_date FROM certificate WHERE "
                    + CERT_W + " ORDER BY expiration_date LIMIT 15", [p['days']])


# ---------------- mission subscriptions ----------------

STALE_SUB = ("client_uid NOT IN (SELECT e.uid FROM client_endpoint e JOIN client_endpoint_event v ON v.client_endpoint_id = e.id "
             "WHERE v.created_ts >= now() - make_interval(days => %s) AND e.uid IS NOT NULL)")


def subs_plan(ch, p):
    ch.delete('mission_subscription', STALE_SUB, [p['days']])


def subs_sample(db, p):
    return db.query("SELECT m.name AS mission, s.client_uid, s.username, s.create_time FROM mission_subscription s "
                    "JOIN mission m ON m.id = s.mission_id WHERE " + STALE_SUB.replace('client_uid', 's.client_uid', 1)
                    + " ORDER BY s.create_time LIMIT 15", [p['days']])


# ---------------- missions ----------------

MISSION_CHILDREN = [('mission_resource', 'mission_id'), ('mission_uid', 'mission_id'), ('mission_keyword', 'mission_id'),
                    ('mission_uid_keyword', 'mission_id'), ('mission_resource_keyword', 'mission_id'),
                    ('mission_layer', 'mission_id'), ('maplayer', 'mission_id'), ('mission_feed', 'mission_id'),
                    ('mission_external_data', 'mission_id'), ('mission_subscription', 'mission_id'),
                    ('mission_invitation', 'mission_id')]


SYSTEM = "name NOT IN ('exchecktemplates', 'citrap')"     # TAK Server's own missions: never removed


def missions_where(p):
    if p['mode'] == 'ids':
        return 'id = ANY(%s) AND ' + SYSTEM, [p['ids']]
    w = [SYSTEM, "COALESCE(GREATEST(last_edited, (SELECT max(ts) FROM mission_change c WHERE c.mission_id = mission.id)), create_time) "
         "< now() - make_interval(days => %s)"]
    a = [p['days']]
    if p.get('noSubscribers'):
        w.append('id NOT IN (SELECT mission_id FROM mission_subscription WHERE mission_id IS NOT NULL)')
    if p.get('emptyOnly'):
        w.append('id NOT IN (SELECT mission_id FROM mission_uid WHERE mission_id IS NOT NULL) '
                 'AND id NOT IN (SELECT mission_id FROM mission_resource WHERE mission_id IS NOT NULL)')
    w.append('id NOT IN (SELECT parent_mission_id FROM mission WHERE parent_mission_id IS NOT NULL)')
    return ' AND '.join(w), a


def missions_check(p):
    mode = p.get('mode', 'inactive')
    out = {'mode': mode, 'noSubscribers': bool(p.get('noSubscribers')), 'emptyOnly': bool(p.get('emptyOnly'))}
    if mode == 'ids':
        try:
            out['ids'] = [int(i) for i in p.get('ids') or []][:1000]
        except (TypeError, ValueError):
            raise ValueError('Not a list of Data Syncs.')
        if not out['ids']:
            raise ValueError('Select Data Syncs first.')
    else:
        out['days'] = _days(p)
    return out


def missions_plan(ch, p, copy_only=False):
    """copy_only: keep undo copies only; TAK Server's own API deletes the missions afterwards (so its
    caches and the subscribed devices hear about it)."""
    w, a = missions_where(p)
    sub = 'SELECT id FROM mission WHERE ' + w
    op = ch.copy if copy_only else ch.delete
    for t, col in MISSION_CHILDREN:
        op(t, '%s IN (%s)' % (col, sub), a)
    op('mission', w, a)


def missions_sample(db, p):
    w, a = missions_where(p)
    return db.query("SELECT id, name, creatoruid, create_time, last_edited FROM mission WHERE " + w + " ORDER BY name LIMIT 30", a)


TASKS = {
    'cot': {'title': 'CoT history (positions, markers, shapes)', 'check': cot_check, 'plan': cot_plan, 'sample': cot_sample,
            'main': 'cot_router'},
    'chat': {'title': 'GeoChat messages', 'check': lambda p: {'days': _days(p)}, 'plan': chat_plan, 'sample': chat_sample,
             'main': 'cot_router_chat'},
    'events': {'title': 'Device connect/disconnect history', 'check': lambda p: {'days': _days(p)}, 'plan': events_plan,
               'sample': events_sample, 'main': 'client_endpoint_event'},
    'endpoints': {'title': 'Devices not seen for a long time', 'check': lambda p: {'days': _days(p, lo=7)}, 'plan': endpoints_plan,
                  'sample': endpoints_sample, 'main': 'client_endpoint'},
    'logs': {'title': 'ATAK error logs sent to the server', 'check': lambda p: {'days': _days(p)}, 'plan': logs_plan,
             'sample': logs_sample, 'main': 'error_logs'},
    'files': {'title': 'Data packages', 'check': files_check, 'plan': files_plan, 'sample': files_sample, 'main': 'resource'},
    'certs': {'title': 'Expired enrollment certificates', 'check': lambda p: {'days': _days(p, lo=0)}, 'plan': certs_plan,
              'sample': certs_sample, 'main': 'certificate'},
    'subs': {'title': 'Data Sync subscriptions of devices not seen', 'check': lambda p: {'days': _days(p, lo=7)}, 'plan': subs_plan,
             'sample': subs_sample, 'main': 'mission_subscription'},
    'missions': {'title': 'Data Syncs', 'check': missions_check, 'plan': missions_plan, 'sample': missions_sample,
                 'main': 'mission'},
}


def preview(db, store, name, params):
    t = TASKS.get(name)
    if not t:
        raise ValueError('No such cleanup.')
    p = t['check'](params or {})
    ch = Change(db, store, t['title'], None, dry_run=True)
    with ch:
        t['plan'](ch, p)
    try:
        sample = t['sample'](db, p)
    except Exception:
        sample = []
    # how big the undo copy gets: rows x the table's average row size (indexes are not copied)
    sizes = {r['name']: (r['heap'] or 0) / max(1, r['live'] or 1) for r in db.tables()}
    undo_bytes = int(sum(n * sizes.get(tb, 0) for tb, n in ch.summary.items()))
    return {'params': p, 'counts': ch.summary, 'total': sum(ch.summary.values()), 'main': ch.summary.get(t['main'], 0),
            'sample': sample, 'title': t['title'], 'undoBytes': undo_bytes}


def apply(db, store, name, params, user, title=None):
    t = TASKS[name]
    p = t['check'](params or {})
    ch = Change(db, store, title or t['title'], user, kind='cleanup:' + name)
    ch.extra['params'] = p
    with ch:
        t['plan'](ch, p)
    return ch


# ---------------- groups ----------------

def group_refs(db, bitpos_list):
    """{bitpos: {table: rows}} of fresh counts (one pass per table)."""
    want = set(bitpos_list)
    out = {b: {} for b in want}
    for t in GROUP_TABLES:
        if not db.has_table(t):
            continue
        for r in db.query("SELECT groups::text AS g, count(*) AS n FROM %s WHERE groups IS NOT NULL GROUP BY groups" % t, timeout_s=3600):
            for b in bits_of(r['g']) & want:
                out[b][t] = out[b].get(t, 0) + r['n']
    return out


def delete_groups_plan(ch, names):
    ch.delete('active_group_cache', 'groupname = ANY(%s)', [names])
    ch.delete('groups', 'name = ANY(%s)', [names])


def rename_group_plan(ch, old, new):
    ch.update('groups', 'name = %s', 'name = %s', [old], [new], cols=['name'])
    ch.update('active_group_cache', 'groupname = %s', 'groupname = %s', [old], [new], cols=['groupname'])


def merge_groups_plan(ch, src_bit, dst_bit, tables):
    """Rows that carry group src also get group dst (src stays set, so nothing loses access)."""
    b1, b2 = int(src_bit), int(dst_bit)
    for t in tables:
        cond = ('length(groups) > {s} AND get_bit(groups, length(groups) - 1 - {s}) = 1 AND length(groups) > {d} '
                'AND get_bit(groups, length(groups) - 1 - {d}) = 0').format(s=b1, d=b2)
        ch.update(t, 'groups = set_bit(groups, length(groups) - 1 - %d, 1)' % b2, cond, cols=['groups'])
