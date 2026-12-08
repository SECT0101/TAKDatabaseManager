// SPDX-License-Identifier: AGPL-3.0-or-later
// TDBM - TAK Database Manager: page logic.
'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
let B = null;                 // /api/boot
let tab = 'dash';
let jobTimer = null, jobId = null;
const loaded = {};

// ---------------- helpers ----------------

function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k === 'style') e.style.cssText = v;
    else if (k === 'text') e.textContent = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (['checked', 'disabled', 'selected', 'value'].includes(k)) e[k] = v;
    else e.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat()) if (kid !== null && kid !== undefined && kid !== false) e.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  return e;
}

async function api(method, path, data) {
  const opt = { method, headers: { 'X-TDBM': '1' }, credentials: 'same-origin' };
  if (data instanceof FormData) opt.body = data;
  else if (data !== undefined) { opt.body = JSON.stringify(data); opt.headers['Content-Type'] = 'application/json'; }
  const r = await fetch(path, opt);
  const type = r.headers.get('Content-Type') || '';
  const body = type.includes('json') ? await r.json() : await r.text();
  if (r.status === 401 && B && B.auth === 'local') { location.href = '/login'; throw new Error('Signed out'); }
  if (!r.ok) {
    const errs = body && body.errors ? body.errors : [typeof body === 'string' && body ? body : 'Request failed (HTTP ' + r.status + ')'];
    const e = new Error(errs.join('\n')); e.errors = errs; e.status = r.status; throw e;
  }
  return body;
}

function size(n) {
  if (n === null || n === undefined) return '';
  n = Number(n);
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
  if (n < 1073741824) return (n / 1048576).toFixed(1) + ' MB';
  return (n / 1073741824).toFixed(2) + ' GB';
}
// "1 row", "2 rows"
function pl(n, one, many) { return num(n) + ' ' + (n === 1 ? one : many); }
const num = n => (n === null || n === undefined) ? '' : Number(n).toLocaleString();
function when(iso) { if (!iso) return ''; const d = new Date(iso); return isNaN(d) ? String(iso) : d.toLocaleString(); }
function ago(iso) {
  if (!iso) return 'never';
  const d = new Date(iso); if (isNaN(d)) return String(iso);
  const s = (Date.now() - d) / 1000;
  if (s < 90) return 'just now';
  if (s < 5400) return Math.round(s / 60) + ' min ago';
  if (s < 129600) return Math.round(s / 3600) + ' h ago';
  if (s < 86400 * 60) return Math.round(s / 86400) + ' days ago';
  if (s < 86400 * 730) return Math.round(s / 86400 / 30) + ' months ago';
  return (s / 86400 / 365).toFixed(1) + ' years ago';
}
function daysSince(iso) { if (!iso) return Infinity; return (Date.now() - new Date(iso)) / 86400000; }
function debounce(fn, ms) { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }
const chip = (t, cls = '') => el('span', { class: 'chip ' + cls, text: t });
const tag = (t, cls) => el('span', { class: 'status-tag ' + cls, text: t });
const mm = () => B.maintenance && B.maintenance.on;

// ---------------- dialogs ----------------

function dialog(title, body, buttons = [{ text: 'OK', primary: true }]) {
  return new Promise(resolve => {
    $('#modal-title').textContent = title;
    $('#modal-body').replaceChildren(...(Array.isArray(body) ? body : [body]));
    const foot = $('#modal-foot'); foot.replaceChildren();
    const close = v => { $('#modal').hidden = true; document.removeEventListener('keydown', esc); resolve(v); };
    const esc = e => { if (e.key === 'Escape') close(null); };
    document.addEventListener('keydown', esc);
    for (const btn of buttons) {
      const b = el('button', { type: 'button', class: btn.primary ? 'primary' : (btn.danger ? 'danger' : ''), text: btn.text });
      b.addEventListener('click', async () => {
        if (btn.action) {
          b.disabled = true;
          let keep;
          try { keep = await btn.action(); } finally { b.disabled = false; }
          if (keep === false) return;
          close(keep === undefined ? btn.value : keep);
          return;
        }
        close(btn.value === undefined ? btn.text : btn.value);
      });
      foot.append(b);
    }
    $('#modal').hidden = false;
    const first = $('#modal-body').querySelector('input:not([type=checkbox]),select,textarea') || foot.querySelector('.primary');
    if (first) first.focus();
  });
}
const errorList = errs => el('div', { class: 'errors' }, el('ul', {}, (errs || []).map(e => el('li', { text: e }))));
const showErrors = (title, e) => dialog(title, errorList(e.errors || [e.message]));
const confirmBox = (title, text, yes = 'Yes') => dialog(title, el('p', { text }), [{ text: yes, primary: true, value: true }, { text: 'Cancel', value: false }]);

// typed confirmation: returns an input that must match `phrase`
function typeConfirm(phrase, what) {
  const inp = el('input', { type: 'text', autocomplete: 'off', spellcheck: 'false' });
  const box = el('div', { class: 'typeconfirm' }, el('div', {}, what || 'To go ahead, type ', el('code', { text: phrase }), ' below:'), inp);
  box.input = inp;
  box.ok = () => inp.value.trim().toUpperCase() === phrase.toUpperCase();
  return box;
}

async function needMM() {
  if (mm()) return true;
  const r = await dialog('Maintenance Mode is off', [el('p', { text: 'Changes are only allowed in Maintenance Mode. It turns itself off after ' + B.settings.maintenanceMinutes + ' minutes.' })],
    [{ text: 'Turn it on', primary: true, value: true }, { text: 'Cancel', value: false }]);
  if (!r) return false;
  await setMM(true);
  return mm();
}

// ---------------- maintenance mode ----------------

let mmTimer = null;
function showSafety() {
  const on = mm();
  $('#safety').className = 'safety ' + (on ? 'mm' : 'ro');
  $('#safety-lock').textContent = on ? 'MAINTENANCE MODE' : 'READ-ONLY';
  const left = on ? Math.max(0, Math.round((B.maintenance.until * 1000 - Date.now()) / 1000)) : 0;
  $('#safety-text').textContent = on
    ? 'Changes are allowed for ' + Math.floor(left / 60) + ':' + String(left % 60).padStart(2, '0') + ' more (turned on by ' + (B.maintenance.by || '?') + '). Every change is previewed first and can be undone.'
    : 'Looking around is safe: nothing can change. Turn on Maintenance Mode to make changes.';
  $('#btn-mm').textContent = on ? 'Turn off now' : 'Turn on Maintenance Mode';
  if (on && left <= 0) { B.maintenance = { on: false }; showSafety(); }
}
async function setMM(on) {
  try {
    B.maintenance = await api('POST', '/api/maintenance', { on, minutes: B.settings.maintenanceMinutes });
  } catch (e) { showErrors('Maintenance Mode', e); }
  showSafety();
}

// ---------------- jobs ----------------

function watchJob(id, onDone) {
  jobId = id;
  $('#jobpanel').hidden = false;
  $('#job-spin').hidden = false;
  clearInterval(jobTimer);
  const tick = async () => {
    let j;
    try { j = await api('GET', '/api/jobs/' + id); } catch (_) { return; }
    $('#job-title').textContent = j.title + (j.state === 'running' ? '' : ' - ' + j.state.toUpperCase());
    $('#job-log').textContent = j.log.slice(-12).join('\n');
    $('#job-log').scrollTop = 1e9;
    if (j.state !== 'running') {
      clearInterval(jobTimer); jobTimer = null;
      $('#job-spin').hidden = true;
      if (onDone) onDone(j);
    }
  };
  tick();
  jobTimer = setInterval(tick, 1200);
}
async function jobLog(id) {
  const j = await api('GET', '/api/jobs/' + (id || jobId));
  dialog(j.title + ' (' + j.state + ')', el('pre', { class: 'joblog', text: j.log.join('\n') }));
}
function startJob(promise, onDone) {
  return promise.then(r => { watchJob(r.job, onDone); return r; }).catch(e => showErrors('Could not start', e));
}

// ---------------- tabs ----------------

function showTab(name) {
  tab = name;
  $$('#tabs button').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  $$('.tab').forEach(s => { s.hidden = s.id !== 'tab-' + name; });
  const fn = { dash: loadDash, backups: loadBackups, cleanup: loadCleanup, users: loadUsers, missions: loadMissions, files: loadFiles,
    cot: loadCot, maint: loadMaint, fixit: async () => {}, sql: loadSql, history: loadHistory, audit: loadAudit, settings: loadSettings }[name];
  if (fn) fn().catch(e => showErrors('Could not load', e));
}

// ---------------- Dashboard ----------------

const TABLE_WHAT = {
  cot_router: 'CoT history: positions, markers, shapes', cot_router_chat: 'GeoChat messages', resource: 'Data packages and uploaded files',
  client_endpoint_event: 'Device connect/disconnect history', client_endpoint: 'Devices seen', mission: 'Data Syncs',
  mission_change: 'Data Sync change log', mission_resource: 'Files in Data Syncs', mission_uid: 'Items in Data Syncs',
  error_logs: 'ATAK logs sent to the server', certificate: 'Enrolled certificates', groups: 'Groups (channels)',
  cot_image: 'Images attached to CoT', cot_thumbnail: 'Thumbnails', mission_subscription: 'Data Sync subscriptions',
  spatial_ref_sys: 'PostGIS reference data', video_connections_v2: 'Video feeds', data_feed: 'Data feeds', fed_event: 'Federation events', fed_event_kind_pl: 'Federation event kinds (lookup list)', group_type_pl: 'Group types (lookup list)', data_feed_type_pl: 'Data feed types (lookup list)',
};

async function loadDash() {
  const d = await api('GET', '/api/dashboard');
  const c = $('#dash-cards'); c.replaceChildren();
  const card = (k, v, s, cls, go) => c.append(el('div', { class: 'card ' + (cls || ''), style: go ? 'cursor:pointer' : null, onclick: go ? () => showTab(go) : null },
    el('div', { class: 'k', text: k }), el('div', { class: 'v', text: v }), el('div', { class: 's', text: s || '' })));
  const db = d.db;
  card('Database', db.ok ? size(db.size) : 'DOWN', db.ok ? 'PostgreSQL ' + (db.version || '').split(' ')[0] + ', PostGIS ' + (db.postgis || 'missing') : (db.error || ''), db.ok ? 'good' : 'bad', 'fixit');
  card('TAK Server', d.tak.up ? 'UP' : (d.tak.up === false ? 'NOT ANSWERING' : '?'), d.tak.version || '', d.tak.up ? 'good' : (d.tak.up === false ? 'bad' : ''), 'maint');
  const lb = d.lastBackup;
  card('Last backup', lb ? ago(lb.created) : 'NONE', lb ? ((lb.verified && lb.verified.ok) ? 'test-restored OK' : 'not test-restored') + ' · ' + d.backups + ' kept' : 'Make one on the Backups tab',
    !lb ? 'bad' : (daysSince(lb.created) > 7 ? 'warn' : 'good'), 'backups');
  if (db.ok) {
    card('CoT history', num(d.counts.cot_router), d.cot && d.cot.oldest ? 'oldest ' + ago(d.cot.oldest) : '', '', 'cot');
    card('Devices', num((d.devices || {}).day || 0) + ' today', num((d.devices || {}).week || 0) + ' this week, ' + num((d.devices || {}).total || 0) + ' known', '', 'users');
    card('Data Syncs', num(d.counts.mission), pl(d.counts.mission_subscription || 0, 'subscription', 'subscriptions'), '', 'missions');
    card('Data packages', num((d.files || {}).n || 0), size((d.files || {}).size || 0), '', 'files');
    card('Connections', db.conns + ' / ' + db.max_conn, (db.tak_conns || 0) + ' from TAK Server', db.conns > 0.8 * db.max_conn ? 'warn' : '', 'maint');
    const disk = d.disk; const used = disk.total ? 100 - 100 * disk.free / disk.total : 0;
    card('Backup disk', Math.round(used) + '% used', size(disk.free) + ' free', used > 90 ? 'bad' : used > 80 ? 'warn' : '', 'backups');
    if (d.dbDisk) { const dd = d.dbDisk; const u2 = dd.total ? 100 - 100 * dd.free / dd.total : 0;
      card('Database disk', Math.round(u2) + '% used', size(dd.free) + ' free', u2 > 90 ? 'bad' : u2 > 80 ? 'warn' : '', 'maint'); }
    const ret = d.retention || {};
    card('CoT retention', ret.found ? (ret.map.cot ? Math.round(ret.map.cot / 86400 * 10) / 10 + ' days' : 'OFF') : '?', 'TAK Server Web Admin > Data Retention', ret.found && !ret.map.cot ? 'warn' : '', 'cleanup');
  }
  const w = $('#dash-warn'); w.replaceChildren();
  if (!d.warnings.length) w.append(el('li', { class: 'lv-ok' }, el('span', { class: 'dot ok' }), el('span', { class: 't', text: 'Nothing needs attention.' })));
  for (const x of d.warnings) w.append(el('li', { class: 'lv-' + x.level }, el('span', { class: 'dot ' + x.level }), el('span', { class: 't', text: x.text }),
    x.go ? el('button', { type: 'button', class: 'small', text: 'Go', onclick: () => showTab(x.go) }) : null));
  const tb = $('#dash-tables tbody'); tb.replaceChildren();
  const total = d.tables.reduce((a, t) => a + t.total, 0) || 1;
  for (const t of d.tables) {
    tb.append(el('tr', {}, el('td', { class: 'mono', text: t.name }), el('td', { text: TABLE_WHAT[t.name] || '' }), el('td', { class: 'num', text: num(t.live) }),
      el('td', { class: 'num', text: size(t.total) }), el('td', {}, el('div', { class: 'bar' }, el('i', { style: 'width:' + Math.max(1, 100 * t.total / total) + '%' })))));
  }
}

// ---------------- Backups ----------------

async function loadBackups() {
  const r = await api('GET', '/api/backups');
  const disk = r.disk; const used = disk.total ? 100 - 100 * disk.free / disk.total : 0;
  $('#bk-disk').replaceChildren(el('span', { text: 'Backup disk: ' }), el('div', { class: 'bar ' + (used > 90 ? 'bad' : used > 80 ? 'warn' : ''), style: 'width:180px;display:inline-block' }, el('i', { style: 'width:' + used + '%' })),
    el('span', { text: ' ' + Math.round(used) + '% used, ' + size(disk.free) + ' free' }));
  const tb = $('#bk-table tbody'); tb.replaceChildren();
  if (!r.backups.length) tb.append(el('tr', {}, el('td', { colspan: 7, class: 'empty', text: 'No backups yet. Make the first one above.' })));
  for (const b of r.backups) {
    const v = b.verified;
    const checked = v ? (v.ok ? tag(v.level === 'restore' ? 'test-restored' : 'reads back', 'ok') : tag('FAILED', 'bad')) : tag('not checked', 'muted');
    if (v) checked.title = v.detail + ' (' + when(v.time) + ')';
    const kind = { manual: 'by hand', scheduled: 'scheduled', safety: 'safety', upload: 'uploaded' }[b.kind] || b.kind || '';
    tb.append(el('tr', {},
      el('td', { title: b.id, text: when(b.created) }),
      el('td', { class: 'grow', text: b.label || '' }),
      el('td', {}, chip(kind, b.kind === 'safety' ? 'warn' : '')),
      el('td', { class: 'num', text: size(b.size) }),
      el('td', {}, checked),
      el('td', { class: 'muted', text: (b.pgMajor ? 'PG ' + b.pgMajor : '') + (b.schema ? ' · schema ' + b.schema : '') + (b.takVersion ? ' · ' + b.takVersion : '') }),
      el('td', {}, el('div', { class: 'btns' },
        el('button', { type: 'button', class: 'small', text: 'Check', title: 'Test-restore into a scratch database', onclick: () => startJob(api('POST', '/api/backups/' + b.id + '/verify'), loadBackups) }),
        el('a', { class: 'button small', href: '/api/backups/' + b.id + '/download', text: 'Download' }),
        el('button', { type: 'button', class: 'small', text: 'Restore...', onclick: () => restoreDialog(b, r.canSwap) }),
        el('button', { type: 'button', class: 'small danger', text: 'Delete', onclick: () => deleteBackup(b) })))));
  }
  const s = r.schedule, t = r.retention;
  $('#sch-on').checked = s.enabled; $('#sch-every').value = s.every; $('#sch-wd').value = s.weekday; $('#sch-time').value = s.time;
  $('#sch-verify').checked = s.verify; $('#ret-keep').value = t.keep; $('#ret-days').value = t.days; $('#ret-manual').checked = t.keepManual;
  $('#sch-wd').hidden = s.every !== 'weekly';
  const cb = $('#bk-copies tbody'); cb.replaceChildren();
  if (!r.copies.length) cb.append(el('tr', {}, el('td', { colspan: 4, class: 'empty', text: 'None.' })));
  for (const c of r.copies) {
    const why = { before: 'The live database from before a restore', test: 'Test restore (to look at)', rolledback: 'A restore that was rolled back', 'new': 'Left over from a restore that stopped' }[c.kind] || '';
    cb.append(el('tr', {}, el('td', { class: 'mono', text: c.name }), el('td', { text: why }), el('td', { class: 'num', text: size(c.size) }),
      el('td', {}, el('button', { type: 'button', class: 'small danger', text: 'Remove...', onclick: () => dropCopy(c) }))));
  }
  const st = r.restore, box = $('#bk-restore-state');
  box.hidden = !(st && st.old);
  if (st && st.old) {
    box.replaceChildren(el('h3', { text: 'Last restore' }),
      el('p', {}, 'Backup ', el('b', { text: st.backup }), ' was restored ' + when(st.time) + ' by ' + st.user + '. The database from before is kept as ', el('code', { text: st.old }),
        '. A safety backup of it was made too (' + st.safety + ').'),
      el('div', { class: 'btnrow' }, el('button', { type: 'button', text: 'Roll back to the database from before...', onclick: rollbackDialog })));
  }
}

async function makeBackup() {
  startJob(api('POST', '/api/backups', { label: $('#bk-label').value, verify: $('#bk-verify').checked }), () => { $('#bk-label').value = ''; loadBackups(); });
}

async function deleteBackup(b) {
  if (!await needMM()) return;
  const tc = typeConfirm('DELETE BACKUP');
  const ok = await dialog('Delete backup', [el('p', {}, 'Delete the backup made ', el('b', { text: when(b.created) }), b.label ? ' (' + b.label + ')' : '', '? This cannot be undone.'), tc],
    [{ text: 'Delete', danger: true, action: async () => { if (!tc.ok()) { tc.input.focus(); return false; }
      try { await api('DELETE', '/api/backups/' + b.id, { confirm: tc.input.value }); return true; } catch (e) { showErrors('Not deleted', e); return false; } } },
     { text: 'Cancel', value: false }]);
  if (ok) loadBackups();
}

async function restoreDialog(b, canSwap) {
  if (!await needMM()) return;
  const mode = el('select', {}, el('option', { value: 'test', text: 'Test restore: into a separate database to look at (the live database is not touched)' }),
    el('option', { value: 'live', text: 'Replace the live database with this backup' }));
  const restart = el('input', { type: 'checkbox', checked: B.settings.restartTak && B.caps.control, disabled: !B.caps.control });
  const tc = typeConfirm('RESTORE');
  const live = el('div', { hidden: true },
    el('div', { class: 'danger-note' }, 'What happens: 1) the backup is restored into a NEW database and checked; 2) a safety backup of the live database is made; 3) ',
      B.caps.control ? 'TAK Server is stopped; 4) the databases are swapped by renaming; 5) TAK Server is started.' : 'the databases are swapped by renaming (TAK Server is disconnected for a moment; restart it afterwards).',
      ' The live database is kept under another name, so you can roll back.'),
    el('label', { class: 'check', style: 'margin-top:8px' }, restart, ' Stop and start TAK Server for the swap' + (B.caps.control ? '' : ' (the TAK control helper is not installed)')),
    tc);
  mode.addEventListener('change', () => { live.hidden = mode.value !== 'live'; });
  const info = el('div', { class: 'kv2' }, 'Backup', el('b', { text: when(b.created) + (b.label ? ' - ' + b.label : '') }),
    'Made from', el('span', { text: (b.dbname || '?') + ' on ' + (b.host || '?') + (b.pg ? ', PostgreSQL ' + b.pg.split(' ')[0] : '') }),
    'TAK schema', el('span', { text: b.schema || 'unknown' }),
    'Rows then', el('span', { text: b.counts ? num(Object.values(b.counts).reduce((a, n) => a + Math.max(0, n), 0)) + ' (CoT: ' + num(b.counts.cot_router || 0) + ')' : 'unknown' }),
    'Checked', el('span', { text: b.verified ? b.verified.detail : 'not yet' }));
  const body = [info, el('p', {}, mode), live];
  if (b.kind === 'upload') body.splice(1, 0, el('div', { class: 'danger-note', text: 'This backup was uploaded. TDBM checked it for commands a TAK Server backup never contains, but only restore backups you trust: restoring runs it as the database superuser.' }));
  if (!canSwap) body.push(el('div', { class: 'errors', text: 'The database user may not create or rename databases, so TDBM cannot restore here.' }));
  await dialog('Restore a backup', body, [{ text: 'Start', primary: true, action: async () => {
    if (mode.value === 'live' && !tc.ok()) { tc.input.focus(); return false; }
    await startJob(api('POST', '/api/backups/' + b.id + '/restore', { mode: mode.value, confirm: tc.input.value, restart: restart.checked }), loadBackups);
    return true;
  } }, { text: 'Cancel', value: false }]);
}

async function rollbackDialog() {
  if (!await needMM()) return;
  const tc = typeConfirm('ROLL BACK');
  await dialog('Roll back the restore', [el('p', { text: 'Swap the database from before the restore back in. The restored one is kept under another name until you remove it. Anything TAK Server stored since the restore stays in the restored copy.' }), tc],
    [{ text: 'Roll back', danger: true, action: async () => { if (!tc.ok()) return false;
      await startJob(api('POST', '/api/restore/rollback', { confirm: tc.input.value }), loadBackups); return true; } }, { text: 'Cancel', value: false }]);
}

async function dropCopy(c) {
  if (!await needMM()) return;
  const tc = typeConfirm('REMOVE');
  await dialog('Remove database copy', [el('p', {}, 'Remove ', el('code', { text: c.name }), ' (' + size(c.size) + ')? This cannot be undone.'), tc],
    [{ text: 'Remove', danger: true, action: async () => { if (!tc.ok()) return false;
      await startJob(api('DELETE', '/api/copies/' + encodeURIComponent(c.name), { confirm: tc.input.value }), loadBackups); return true; } }, { text: 'Cancel', value: false }]);
}

async function uploadBackup(f) {
  if (!f) return;
  if (!await needMM()) return;
  const fd = new FormData(); fd.append('file', f, f.name);
  $('#job-title').textContent = 'Uploading ' + f.name + ' ...'; $('#jobpanel').hidden = false; $('#job-log').textContent = ''; $('#job-spin').hidden = false;
  try { const m = await api('POST', '/api/backups/upload', fd); $('#job-log').textContent = 'Uploaded: ' + m.label + ' (' + pl(m.toc, 'object', 'objects') + '). Use Check to test-restore it.'; }
  catch (e) { showErrors('Upload failed', e); }
  $('#job-spin').hidden = true;
  $('#bk-upload').value = '';
  loadBackups();
}

async function saveSchedule() {
  if (!await needMM()) return;
  try {
    B.settings = await api('PUT', '/api/settings', { schedule: { enabled: $('#sch-on').checked, every: $('#sch-every').value, weekday: $('#sch-wd').value, time: $('#sch-time').value.trim(), verify: $('#sch-verify').checked },
      retention: { keep: $('#ret-keep').value, days: $('#ret-days').value, keepManual: $('#ret-manual').checked } });
    dialog('Saved', el('p', { text: B.settings.schedule.enabled ? 'Scheduled backups are on.' : 'Scheduled backups are off.' }));
  } catch (e) { showErrors('Not saved', e); }
}

// ---------------- change flow: preview -> confirm -> apply -> undo ----------------

function countsTable(counts) {
  const t = el('table', { class: 'list' }, el('thead', {}, el('tr', {}, el('th', { text: 'Table' }), el('th', { class: 'num', text: 'Rows' }))));
  const tb = el('tbody');
  for (const [k, v] of Object.entries(counts || {})) if (v) tb.append(el('tr', {}, el('td', { class: 'mono', text: k }), el('td', { class: 'num', text: num(v) })));
  if (!tb.children.length) tb.append(el('tr', {}, el('td', { colspan: 2, class: 'empty', text: 'Nothing.' })));
  t.append(tb);
  return t;
}
function sampleTable(rows) {
  if (!rows || !rows.length) return null;
  const cols = Object.keys(rows[0]);
  return el('details', {}, el('summary', { text: 'Examples (' + rows.length + ')' }),
    el('div', { class: 'scrollbox', style: 'max-height:240px' }, el('table', { class: 'list' },
      el('thead', {}, el('tr', {}, cols.map(c => el('th', { text: c })))),
      el('tbody', {}, rows.map(r => el('tr', {}, cols.map(c => el('td', { text: /time|date|_ts|last/.test(c) && r[c] ? when(r[c]) : (c === 'size' ? size(r[c]) : (r[c] ?? '')) }))))))));
}

async function doneDialog(title, r, extra) {
  const parts = [el('p', {}, r.removed || r.changed ? el('span', {}, 'Done: ', Object.entries(r.removed || r.changed || {}).filter(([, n]) => n).map(([k, n]) => num(n) + ' ' + k).join(', ') || 'nothing changed', '.') : 'Done.')];
  for (const n of (r.notes || [])) parts.push(el('div', { class: 'safe-note', text: n }));
  if (extra) parts.push(extra);
  const btns = [{ text: 'OK', primary: true }];
  if (r.change) btns.unshift({ text: 'Undo this', action: async () => { await undoChange(r.change); return true; } });
  await dialog(title, parts, btns);
}

async function cleanupFlow(name, params, title) {
  if (!await needMM()) return null;
  let pv;
  try { pv = await api('POST', '/api/cleanup/' + name + '/preview', params); } catch (e) { showErrors(title, e); return null; }
  if (!pv.total) { dialog(title, el('p', { text: 'Nothing to remove with these settings.' })); return null; }
  const tc = pv.confirm ? typeConfirm(pv.confirm) : null;
  const big = (pv.undoBytes || 0) > 1073741824 || pv.undoFits === false;
  const noUndo = el('input', { type: 'checkbox' });
  const undoNote = el('div', { class: 'safe-note', text: 'A copy of every removed row (about ' + size(pv.undoBytes || 0) + ') is kept in the database for ' + B.settings.undoDays + ' days: History & Undo can put it all back.' });
  const body = [el('p', {}, 'This removes ', el('b', { text: pl(pv.total, 'row', 'rows') }), ':'), countsTable(pv.counts), sampleTable(pv.sample), undoNote,
    big ? el('div', { class: 'danger-note' }, 'The undo copy is big (' + size(pv.undoBytes) + ') and needs that much free disk on the database server while it is kept' + (pv.dbFree != null ? ' (' + size(pv.dbFree) + ' free now' + (pv.undoFits === false ? ': too little, so remove fewer rows or go without an undo copy' : '') + ')' : '') + '. ',
      el('label', { class: 'check', style: 'display:flex;margin-top:6px' }, noUndo, ' Remove without an undo copy (needs a backup from the last 24 hours that passed a test restore)')) : null, tc];
  let result = null;
  await dialog(title + ': preview', body, [{ text: 'Remove ' + pl(pv.total, 'row', 'rows'), danger: true, action: async () => {
    if (tc && !tc.ok()) { tc.input.focus(); return false; }
    try { result = await api('POST', '/api/cleanup/' + name + '/apply', { token: pv.token, confirm: tc ? tc.input.value : '', noUndo: big && noUndo.checked }); return true; }
    catch (e) { showErrors('Nothing was removed', e); return false; }
  } }, { text: 'Cancel', value: false }]);
  if (result && result.job) {      // big cleanup: runs as a job, the result comes when it is done
    return new Promise(resolve => watchJob(result.job, async jb => {
      if (jb.state === 'done' && jb.result) { await doneDialog(title, jb.result); resolve(jb.result); }
      else { await showErrors(title, { errors: [jb.error || 'The cleanup did not finish; nothing was removed.'] }); resolve(null); }
    }));
  }
  if (result) await doneDialog(title, result);
  return result;
}

async function undoChange(id, force) {
  if (!await needMM()) return;
  try {
    let r;
    try { r = await api('POST', '/api/changes/' + id + '/undo', { force: !!force }); }
    catch (e) {
      if (e.status !== 409) throw e;
      if (!await confirmBox('Newer changes first?', e.errors.join(' '), 'Undo this one anyway')) return;
      r = await api('POST', '/api/changes/' + id + '/undo', { force: true });
    }
    const show = async x => {
      const parts = [el('p', { text: 'Put back: ' + (Object.entries(x.restored || {}).filter(([, n]) => n).map(([k, n]) => num(n) + ' ' + k).join(', ') || 'the directory changes') + '.' })];
      for (const n of x.notes || []) parts.push(el('div', { class: 'safe-note', text: n }));
      await dialog('Undone', parts);
      if (tab === 'history') loadHistory();
    };
    if (r.job) { watchJob(r.job, jb => jb.state === 'done' && jb.result ? show(jb.result) : showErrors('Undo', { errors: [jb.error || 'Undo did not finish; nothing was changed.'] })); return; }
    await show(r);
  } catch (e) { showErrors('Could not undo', e); }
  if (tab === 'history') loadHistory();
}

// ---------------- Cleanup ----------------

const CLEAN = [
  { name: 'cot', title: 'CoT history', text: 'Old positions, markers and shapes. TAK Server keeps every CoT forever unless a retention policy is set.',
    fields: [['days', 'Older than', 'number', 90, 'days'], ['type', 'Only types starting with', 'text', '', 'e.g. a-f-G (blank = all)'], ['uid', 'Only this UID', 'text', ''], ['keepLatest', 'Keep the newest report of every UID', 'check', true]] },
  { name: 'chat', title: 'GeoChat messages', text: 'Chat history stored on the server.', fields: [['days', 'Older than', 'number', 180, 'days']] },
  { name: 'events', title: 'Connection history', text: 'Device connect and disconnect events (used for "last seen").', fields: [['days', 'Older than', 'number', 180, 'days']] },
  { name: 'endpoints', title: 'Devices not seen', text: 'Devices with no connection in this time, with their history.', fields: [['days', 'Not seen for', 'number', 365, 'days']] },
  { name: 'files', title: 'Expired data packages', text: 'Files whose expiration has passed but are still stored.', fixed: { mode: 'expired' }, fields: [['skipMissions', 'Skip files that are in a Data Sync', 'check', true]] },
  { name: 'files', title: 'Old data packages', text: 'Uploaded files and data packages older than this.', fixed: { mode: 'old' },
    fields: [['days', 'Older than', 'number', 365, 'days'], ['minMB', 'Only files of at least', 'number', 0, 'MB'], ['skipMissions', 'Skip files that are in a Data Sync', 'check', true]] },
  { name: 'files', title: 'Duplicate data packages', text: 'The same file uploaded more than once: keeps the newest copy of each.', fixed: { mode: 'duplicates' }, fields: [] },
  { name: 'logs', title: 'ATAK error logs', text: 'Debug logs devices sent to the server.', fields: [['days', 'Older than', 'number', 90, 'days']] },
  { name: 'certs', title: 'Expired enrollment certificates', text: 'Certificates handed out by enrollment that have expired. Revoked certificates that have not expired are never removed.', fields: [['days', 'Expired more than', 'number', 30, 'days ago']] },
  { name: 'subs', title: 'Stale Data Sync subscriptions', text: 'Subscriptions of devices that have not connected in this time.', fields: [['days', 'Device not seen for', 'number', 180, 'days']] },
  { name: 'missions', title: 'Inactive Data Syncs', text: 'Data Syncs with no change in this time. TAK Server\'s own Data Syncs are never removed.',
    fields: [['days', 'No activity for', 'number', 365, 'days'], ['noSubscribers', 'Only Data Syncs nobody subscribes to', 'check', true], ['emptyOnly', 'Only empty Data Syncs', 'check', false]] },
];

async function loadCleanup() {
  $('#cl-undodays').textContent = B.settings.undoDays;
  if (loaded.cleanup) return;
  loaded.cleanup = true;
  const box = $('#cl-tools');
  for (const c of CLEAN) {
    const inputs = {};
    const rows = c.fields.map(([k, label, type, def, unit]) => {
      if (type === 'check') { inputs[k] = el('input', { type: 'checkbox', checked: def }); return el('label', { class: 'check' }, inputs[k], ' ' + label); }
      inputs[k] = el('input', { type: type === 'number' ? 'number' : 'text', value: def, min: type === 'number' ? 0 : null, style: type === 'number' ? 'width:80px' : 'width:150px' });
      return el('label', { class: 'row' }, label + ' ', inputs[k], unit ? el('span', { class: 'muted', text: unit }) : null);
    });
    const params = () => { const p = Object.assign({}, c.fixed || {}); for (const [k, i] of Object.entries(inputs)) p[k] = i.type === 'checkbox' ? i.checked : i.value; return p; };
    box.append(el('div', { class: 'tool' }, el('h3', { text: c.title }), el('div', { class: 'note', text: c.text }), rows, el('div', { class: 'grow' }),
      el('div', { class: 'btnrow' }, el('button', { type: 'button', text: 'Preview...', onclick: () => cleanupFlow(c.name, params(), c.title) }))));
  }
}

// ---------------- Users & Groups ----------------

let users = null, groups = null, devices = null;
async function loadUsers() {
  const sub = $('.subtabs button.active').dataset.sub;
  if (sub === 'u') return loadUserList();
  if (sub === 'g') return loadGroups();
  return loadDevices();
}

async function loadUserList(force) {
  if (!users || force) users = await api('GET', '/api/users');
  const src = { authentik: 'Users come from Authentik (TAK Server reads their tak_ groups through LDAP). Changes here change Authentik.',
    file: 'Users come from TAK Server\'s UserAuthenticationFile.xml. Changes here change that file (a copy is kept first).',
    off: 'TDBM cannot see where TAK Server gets its users on this server, so only devices are listed.' }[users.mode] || '';
  $('#us-src').textContent = src + (users.error ? ' (Directory error: ' + users.error + ')' : '');
  const q = $('#us-q').value.trim().toLowerCase(), f = $('#us-f').value, stale = B.settings.staleDays;
  const tb = $('#us-table tbody'); tb.replaceChildren();
  let n = 0;
  for (const u of users.users) {
    if (q && !((u.name || '').toLowerCase().includes(q) || (u.groups || []).some(g => g.toLowerCase().includes(q)) || (u.devices || []).some(d => (d.callsign || '').toLowerCase().includes(q)))) continue;
    if (f === 'nogroups' && (u.groups || []).length) continue;
    if (f === 'stale' && !(u.lastSeen && daysSince(u.lastSeen) > stale)) continue;
    if (f === 'never' && u.lastSeen) continue;
    if (f === 'disabled' && u.active !== false) continue;
    if (f === 'device' && u.source !== 'device') continue;
    n++;
    const st = [];
    if (u.protected) st.push(tag('protected', 'info'));
    if (u.active === false) st.push(tag('disabled', 'bad'));
    if (u.admin) st.push(tag('TAK admin', 'warn'));
    if (!u.lastSeen) st.push(tag('never connected', 'muted'));
    else if (daysSince(u.lastSeen) > stale) st.push(tag('not seen ' + Math.round(daysSince(u.lastSeen)) + ' d', 'warn'));
    const where = { authentik: 'Authentik', file: 'User file', device: 'device only' }[u.source] || u.source;
    tb.append(el('tr', {},
      el('td', {}, el('b', { text: u.name || '(no user name)' }), u.display && u.display !== u.name ? el('div', { class: 'muted', text: u.display }) : null),
      el('td', { text: where }),
      el('td', { class: 'grow' }, (u.groups || []).map(g => chip(g + ((u.dirs || {})[g] === 'out' ? ' (read)' : (u.dirs || {})[g] === 'in' ? ' (write)' : '')))),
      el('td', { class: 'grow' }, (u.devices || []).map(d => chip(d.callsign || d.uid, 'muted'))),
      el('td', { text: u.lastSeen ? ago(u.lastSeen) : '', title: u.lastSeen ? when(u.lastSeen) : '' }),
      el('td', {}, st),
      el('td', {}, el('div', { class: 'btns' }, userButtons(u)))));
  }
  $('#us-count').textContent = n + ' of ' + users.users.length;
}

function userButtons(u) {
  if (u.protected) return [];
  const b = [];
  if (u.source === 'authentik' || u.source === 'file') b.push(el('button', { type: 'button', class: 'small', text: 'Groups...', onclick: () => editGroups(u) }));
  if (u.akAdmin) { b.push(tag('Authentik admin', 'info')); return b; }   // disable/delete admins in Authentik itself
  if (u.source === 'authentik') b.push(el('button', { type: 'button', class: 'small', text: u.active === false ? 'Enable' : 'Disable', onclick: () => userAction(u, u.active === false ? 'enable' : 'disable') }));
  if (u.source !== 'device') b.push(el('button', { type: 'button', class: 'small danger', text: 'Delete...', onclick: () => userAction(u, 'delete') }));
  for (const d of (u.source === 'device' ? u.devices : [])) b.push(el('button', { type: 'button', class: 'small danger', text: 'Forget device...', onclick: () => forgetDevice(d) }));
  return b;
}

async function userAction(u, act) {
  if (!await needMM()) return;
  let confirm = '';
  if (act === 'delete') {
    const tc = typeConfirm('DELETE ' + u.name);
    const where = u.source === 'authentik' ? 'Authentik' : 'UserAuthenticationFile.xml';
    const ok = await dialog('Delete user', [el('p', {}, 'Delete ', el('b', { text: u.name }), ' from ' + where + '? Their certificates stop working on TAK Server.'),
      u.source === 'authentik' ? el('div', { class: 'safe-note', text: 'Tip: Disable is gentler and easy to reverse. Undo of a delete creates the user again with the same groups, but a password (if any) must be set again.' })
        : el('div', { class: 'safe-note', text: 'A copy of the file is kept, and Undo puts the entry back.' }), tc],
      [{ text: 'Delete', danger: true, action: () => tc.ok() ? true : (tc.input.focus(), false) }, { text: 'Cancel', value: false }]);
    if (!ok) return;
    confirm = tc.input.value;
  } else if (!await confirmBox((act === 'disable' ? 'Disable ' : 'Enable ') + u.name, act === 'disable' ? 'They can no longer sign in or connect until enabled again.' : 'They can sign in and connect again.', act === 'disable' ? 'Disable' : 'Enable')) return;
  try {
    const r = await api('POST', '/api/users/action', { action: act, name: u.name, source: u.source, confirm });
    await doneDialog(r.title, r);
  } catch (e) { showErrors('Not changed', e); }
  loadUserList(true);
}

async function editGroups(u) {
  if (!await needMM()) return;
  const all = Array.from(new Set([...(users.allGroups || []), ...(u.groups || [])])).sort((a, b) => a.localeCompare(b));
  const rows = all.map(g => {
    const sel = el('select', {}, el('option', { value: '', text: '-' }), el('option', { value: 'both', text: 'Read + write' }),
      ...(u.source === 'file' ? [el('option', { value: 'out', text: 'Read only (out)' }), el('option', { value: 'in', text: 'Write only (in)' })] : []));
    sel.value = (u.groups || []).includes(g) ? ((u.dirs || {})[g] || 'both') : '';
    return { g, sel };
  });
  const body = [el('p', {}, 'Groups of ', el('b', { text: u.name }), ':'),
    el('div', { class: 'scrollbox', style: 'max-height:50vh' }, el('table', { class: 'list' }, el('tbody', {}, rows.map(r => el('tr', {}, el('td', { text: r.g }), el('td', {}, r.sel)))))),
    el('div', { class: 'safe-note', text: 'TAK Server is asked to re-read the user right away. Undo puts the old groups back.' })];
  let res = null;
  await dialog('Change groups', body, [{ text: 'Save', primary: true, action: async () => {
    const dirs = {}; const list = [];
    for (const r of rows) if (r.sel.value) { dirs[r.g] = r.sel.value; list.push(r.g); }
    try { res = await api('POST', '/api/users/action', { action: 'groups', name: u.name, source: u.source, groups: list, dirs }); return true; }
    catch (e) { showErrors('Not saved', e); return false; }
  } }, { text: 'Cancel', value: false }]);
  if (res) { await doneDialog(res.title, res); loadUserList(true); }
}

async function forgetDevice(d) {
  if (!await needMM()) return;
  if (!await confirmBox('Forget device', 'Remove ' + (d.callsign || d.uid) + ' and its connection history? It comes back the next time it connects. Undo puts it back.', 'Forget')) return;
  try { const r = await api('POST', '/api/users/action', { action: 'forget', source: 'device', uid: d.uid, callsign: d.callsign, name: '' }); await doneDialog(r.title, r); }
  catch (e) { showErrors('Not removed', e); }
  users = null; devices = null; loadUsers();
}

async function loadGroups(force) {
  if (!groups || force) groups = await api('GET', '/api/groups');
  $('#gr-scan-time').textContent = groups.scan ? '(last scan ' + ago(groups.scan) + ')' : '(not scanned yet: counts are empty)';
  const q = $('#gr-q').value.trim().toLowerCase(), f = $('#gr-f').value;
  const tb = $('#gr-table tbody'); tb.replaceChildren();
  const cls = { 'in use': 'ok', orphaned: 'bad', unused: 'warn', protected: 'info', 'not used yet': 'muted', 'not in directory': 'warn' };
  for (const g of groups.groups) {
    if (q && !g.name.toLowerCase().includes(q)) continue;
    if (f && g.status !== f) continue;
    const cb = el('input', { type: 'checkbox', disabled: g.status !== 'unused' });
    cb.dataset.name = g.name;
    const rowsTitle = Object.entries(g.rows || {}).map(([t, n]) => t + ': ' + num(n)).join('\n');
    const btns = [];
    if (g.inDb && g.status !== 'protected') {
      btns.push(el('button', { type: 'button', class: 'small', text: 'Rename...', onclick: () => groupRename(g) }));
      btns.push(el('button', { type: 'button', class: 'small', text: 'Merge into...', onclick: () => groupMerge(g) }));
    }
    tb.append(el('tr', {}, el('td', { class: 'cb' }, cb), el('td', {}, el('b', { text: g.name }), g.inDb ? el('span', { class: 'muted', text: ' #' + g.bitpos }) : null),
      el('td', {}, tag(g.status, cls[g.status] || 'muted')),
      el('td', {}, (g.sources || []).map(s => chip(s === 'authentik' ? 'Authentik' : 'User file')), g.inDb ? chip('database', 'muted') : null),
      el('td', { class: 'num', text: num(g.members) }), el('td', { class: 'num', text: g.scanned ? num(g.total) : '?', title: rowsTitle }),
      el('td', { text: g.last ? ago(g.last) : '' }), el('td', {}, el('div', { class: 'btns' }, btns))));
  }
}

async function groupDelete() {
  const names = $$('#gr-table tbody input:checked').map(c => c.dataset.name);
  if (!names.length) { dialog('Remove groups', el('p', { text: 'Tick the unused groups to remove first (run "Scan group use" to find them).' })); return; }
  if (!await needMM()) return;
  const pv = await api('POST', '/api/groups/preview', { action: 'delete', names });
  const bad = pv.groups.filter(g => !g.ok);
  if (bad.length) { dialog('Cannot remove', errorList(bad.map(g => g.name + ': ' + g.why.join(', ')))); return; }
  const phrase = 'DELETE ' + names.length + ' GROUPS';
  const tc = typeConfirm(phrase);
  let res = null;
  await dialog('Remove unused groups', [el('p', { text: 'Nothing in the database uses these groups and no user has them' + (pv.scanned ? ' (scan ' + ago(pv.scanned) + '; checked again before removing)' : '') + ':' }), el('p', {}, names.map(n => chip(n))),
    el('div', { class: 'safe-note', text: 'Undo puts them back with the same bit positions.' }), tc],
    [{ text: 'Remove', danger: true, action: async () => { if (!tc.ok()) return false;
      try { res = await api('POST', '/api/groups/apply', { action: 'delete', names, confirm: tc.input.value }); return true; } catch (e) { showErrors('Not removed', e); return false; } } },
     { text: 'Cancel', value: false }]);
  if (res && res.job) watchJob(res.job, async jb => {
    if (jb.state === 'done' && jb.result) { await doneDialog('Groups removed', jb.result); loadGroups(true); }
    else showErrors('Not removed', { errors: [jb.error || 'Nothing was changed.'] });
  });
}

async function groupRename(g) {
  if (!await needMM()) return;
  const inp = el('input', { type: 'text', value: g.name, style: 'width:260px' });
  const ok = await dialog('Rename group', [el('p', {}, 'New name for ', el('b', { text: g.name }), (B.caps.directory === 'authentik' ? ' (without tak_)' : ''), ':'), inp],
    [{ text: 'Next', primary: true, value: true }, { text: 'Cancel', value: false }]);
  if (!ok || !inp.value.trim() || inp.value.trim() === g.name) return;
  let pv;
  try { pv = await api('POST', '/api/groups/preview', { action: 'rename', src: g.name, dst: inp.value.trim() }); } catch (e) { showErrors('Rename', e); return; }
  const tc = typeConfirm('RENAME');
  let res = null;
  await dialog('Rename ' + g.name + ' to ' + pv.dst, [
    el('p', { text: 'Renames the group everywhere at once, so nothing loses access:' }),
    el('ul', {}, el('li', { text: 'in the database: everything tagged ' + g.name + ' (' + pl(g.total, 'row', 'rows') + ') stays visible under the new name' }),
      el('li', { text: (B.caps.directory === 'authentik' ? 'in Authentik: tak_' + g.name + ' becomes tak_' + pv.dst : 'in UserAuthenticationFile.xml') + ' (' + pl(pv.members.length, 'member', 'members') + ')' })),
    el('div', { class: 'safe-note', text: 'Renaming only in Authentik would make TAK Server start a brand-new group, and the old data would disappear from view. Undo renames it back.' }), tc],
    [{ text: 'Rename', primary: true, action: async () => { if (!tc.ok()) return false;
      try { res = await api('POST', '/api/groups/apply', { action: 'rename', src: g.name, dst: pv.dst, confirm: tc.input.value }); return true; } catch (e) { showErrors('Not renamed', e); return false; } } },
     { text: 'Cancel', value: false }]);
  if (res) { await doneDialog('Group renamed', res); loadGroups(true); users = null; }
}

async function groupMerge(g) {
  if (!await needMM()) return;
  const others = groups.groups.filter(x => x.inDb && x.name !== g.name && x.status !== 'protected');
  const sel = el('select', {}, others.map(x => el('option', { value: x.name, text: x.name + ' (' + x.status + ')' })));
  const ok = await dialog('Merge ' + g.name, [el('p', {}, 'Give everything tagged ', el('b', { text: g.name }), ' to this group as well:'), sel],
    [{ text: 'Next', primary: true, value: true }, { text: 'Cancel', value: false }]);
  if (!ok) return;
  let pv;
  try { pv = await api('POST', '/api/groups/preview', { action: 'merge', src: g.name, dst: sel.value }); } catch (e) { showErrors('Merge', e); return; }
  const checks = {};
  const tableRows = Object.entries(pv.rows).filter(([, n]) => n).map(([t, n]) => {
    checks[t] = el('input', { type: 'checkbox', checked: t !== 'cot_router' || n < 200000 });
    return el('label', { class: 'check', style: 'display:flex' }, checks[t], ' ' + t + ': ' + pl(n, 'row', 'rows') + (t === 'cot_router' ? ' (CoT history; undo copy about ' + size(n * pv.undoBytesPerRow) + ')' : ''));
  });
  const move = el('input', { type: 'checkbox', checked: true });
  const rm = el('input', { type: 'checkbox' });
  const tc = typeConfirm('MERGE');
  let res = null;
  await dialog('Merge ' + g.name + ' into ' + pv.dst, [
    el('p', { text: 'Rows tagged ' + g.name + ' also get ' + pv.dst + ' (they keep ' + g.name + ', so nobody loses access):' }),
    tableRows.length ? tableRows : el('p', { class: 'muted', text: 'No rows carry this group.' }),
    el('label', { class: 'check', style: 'display:flex;margin-top:8px' }, move, ' Also add the ' + pl(pv.members.length, 'member', 'members') + ' of ' + g.name + ' to ' + pv.dst),
    B.caps.directory === 'authentik' ? el('label', { class: 'check', style: 'display:flex' }, rm, ' Then remove tak_' + g.name + ' from Authentik') : null,
    el('div', { class: 'safe-note', text: 'Undo takes ' + pv.dst + ' off these rows again and puts the members back.' }), tc],
    [{ text: 'Merge', primary: true, action: async () => { if (!tc.ok()) return false;
      try { res = await api('POST', '/api/groups/apply', { action: 'merge', src: g.name, dst: pv.dst, confirm: tc.input.value, moveMembers: move.checked, removeSource: rm.checked,
        tables: Object.entries(checks).filter(([, c]) => c.checked).map(([t]) => t).concat(Object.keys(pv.rows).filter(t => !pv.rows[t])) }); return true; }
      catch (e) { showErrors('Not merged', e); return false; } } }, { text: 'Cancel', value: false }]);
  if (res && res.job) watchJob(res.job, async jb => {
    if (jb.state === 'done' && jb.result) { await doneDialog('Groups merged', jb.result); loadGroups(true); users = null; }
    else showErrors('Not merged', { errors: [jb.error || 'The merge did not finish; nothing was changed.'] });
  });
}

async function loadDevices(force) {
  if (!users || force) users = await api('GET', '/api/users');
  const q = $('#dv-q').value.trim().toLowerCase();
  const tb = $('#dv-table tbody'); tb.replaceChildren();
  const all = [];
  for (const u of users.users) for (const d of u.devices || []) all.push(Object.assign({ user: u.name, groups: u.groups }, d));
  all.sort((a, b) => String(b.last || '').localeCompare(String(a.last || '')));
  let n = 0;
  for (const d of all) {
    if (q && !`${d.callsign} ${d.user} ${d.uid}`.toLowerCase().includes(q)) continue;
    n++;
    tb.append(el('tr', {}, el('td', {}, el('b', { text: d.callsign || '' })), el('td', { text: d.user || '' }), el('td', { class: 'mono', text: d.uid }),
      el('td', { class: 'grow' }, (d.groups || []).map(g => chip(g))), el('td', { text: d.version || '' }),
      el('td', { text: ago(d.last), title: when(d.last) }), el('td', { class: 'num', text: '' }),
      el('td', {}, el('button', { type: 'button', class: 'small danger', text: 'Forget...', onclick: () => forgetDevice(d) }))));
  }
  $('#dv-count').textContent = pl(n, 'device', 'devices');
}

// ---------------- Missions ----------------

let missions = null;
async function loadMissions(force) {
  if (!missions || force) missions = await api('GET', '/api/missions');
  const q = $('#ms-q').value.trim().toLowerCase(), f = $('#ms-f').value;
  const tb = $('#ms-table tbody'); tb.replaceChildren();
  let n = 0;
  for (const m of missions.missions) {
    if (q && !m.name.toLowerCase().includes(q)) continue;
    if (f === 'inactive' && daysSince(m.lastActivity) < 90) continue;
    if (f === 'nosubs' && m.subscribers) continue;
    if (f === 'empty' && (m.uids || m.files)) continue;
    n++;
    const cb = el('input', { type: 'checkbox', disabled: m.system });
    cb.dataset.id = m.id; cb.dataset.name = m.name;
    tb.append(el('tr', {}, el('td', { class: 'cb' }, cb),
      el('td', {}, el('b', { text: m.name }), m.system ? tag('TAK Server system', 'info') : null, m.password ? chip('password', 'muted') : null, m.invite_only ? chip('invite only', 'muted') : null,
        m.description ? el('div', { class: 'muted', text: m.description }) : null),
      el('td', { class: 'grow' }, (m.groupNames || []).map(g => chip(g, g.startsWith('#') ? 'bad' : ''))),
      el('td', { text: m.creator_callsign || m.creatoruid || '', title: m.creatoruid || '' }),
      el('td', { class: 'num', text: num(m.subscribers) }), el('td', { class: 'num', text: num(m.uids) }), el('td', { class: 'num', text: num(m.files) }),
      el('td', { text: ago(m.lastActivity), title: when(m.lastActivity) }),
      el('td', {}, el('div', { class: 'btns' }, el('button', { type: 'button', class: 'small', text: 'Open', onclick: () => missionDialog(m) })))));
  }
  $('#ms-count').textContent = n + ' of ' + missions.missions.length;
}

async function missionDialog(m) {
  const d = await api('GET', '/api/missions/' + m.id);
  const tbl = (cols, rows, fmt) => el('div', { class: 'scrollbox', style: 'max-height:180px' }, el('table', { class: 'list' }, el('thead', {}, el('tr', {}, cols.map(c => el('th', { text: c })))),
    el('tbody', {}, rows.length ? rows.map(fmt) : el('tr', {}, el('td', { colspan: cols.length, class: 'empty', text: 'None.' })))));
  const body = [el('div', { class: 'kv2' }, 'Created', el('span', { text: when(d.create_time) + ' by ' + (m.creator_callsign || d.creatoruid) }),
    'Groups', el('span', {}, (m.groupNames || []).map(g => chip(g))), 'Expires', el('span', { text: d.expiration > 0 ? when(new Date(d.expiration * 1000).toISOString()) : 'never' }),
    'Keywords', el('span', { text: (d.keywords || []).join(', ') }), 'GUID', el('span', { class: 'mono', text: d.guid || '' })),
  el('h3', { text: 'Subscribers (' + d.subscribers.length + ')' }),
  tbl(['Callsign', 'User', 'Role', 'Since', 'Last seen'], d.subscribers, s => el('tr', {}, el('td', { text: s.callsign || s.client_uid }), el('td', { text: s.username || '' }), el('td', { text: ({ 0: 'owner', 1: 'subscriber', 2: 'read-only' })[s.role_name] || String(s.role_name ?? '') }), el('td', { text: ago(s.create_time) }), el('td', { text: ago(s.last_seen) }))),
  el('h3', { text: 'Files (' + d.files.length + ')' }),
  tbl(['Name', 'Size', 'By', 'When'], d.files, f => el('tr', {}, el('td', { text: f.name }), el('td', { class: 'num', text: size(f.size) }), el('td', { text: f.submitter || '' }), el('td', { text: ago(f.submissiontime) }))),
  el('h3', { text: 'Items (' + d.uids.length + ')' }),
  tbl(['UID', 'Last CoT'], d.uids, u => el('tr', {}, el('td', { class: 'mono', text: u.uid }), el('td', { text: ago(u.last) })))];
  const btns = [];
  if (missions.api) btns.push({ text: 'Download as data package', action: () => { location.href = '/api/missions/' + m.id + '/archive'; return false; } });
  if (!m.system) {
    btns.push({ text: 'New owner...', action: async () => { await missionEdit(m, 'owner'); return true; } });
    btns.push({ text: 'Expiration...', action: async () => { await missionEdit(m, 'exp'); return true; } });
    btns.push({ text: 'Delete...', danger: true, action: async () => { await deleteMissions([m.id], [m.name]); return true; } });
  }
  btns.push({ text: 'Close', primary: true });
  dialog('Data Sync: ' + m.name, body, btns);
}

async function missionEdit(m, what) {
  if (!await needMM()) return;
  const inp = el('input', { type: what === 'owner' ? 'text' : 'number', style: 'width:300px', value: what === 'owner' ? m.creatoruid || '' : '', placeholder: what === 'owner' ? 'Device UID, e.g. ANDROID-...' : 'days (blank = never expires)' });
  let res = null;
  await dialog(what === 'owner' ? 'New owner' : 'Expiration', [el('p', { text: what === 'owner' ? 'Device UID of the new owner (creator) of ' + m.name + ':' : 'Data Sync expires in how many days? Leave blank for never.' }), inp],
    [{ text: 'Save', primary: true, action: async () => {
      try { res = await api('POST', '/api/missions/' + m.id + '/edit', what === 'owner' ? { creatoruid: inp.value } : { expiration: inp.value || 'never' }); return true; }
      catch (e) { showErrors('Not saved', e); return false; } } }, { text: 'Cancel', value: false }]);
  if (res) { await doneDialog('Saved', res); loadMissions(true); }
}

async function deleteMissions(ids, names) {
  if (!ids.length) { dialog('Delete Data Syncs', el('p', { text: 'Tick the Data Syncs to delete first.' })); return; }
  const r = await cleanupFlow('missions', { mode: 'ids', ids }, 'Delete ' + (names.length === 1 ? 'Data Sync ' + names[0] : names.length + ' Data Syncs'));
  if (r) loadMissions(true);
}

// ---------------- Data Packages (resource table) ----------------

let files = [];
async function loadFiles() {
  files = await api('GET', '/api/files?q=' + encodeURIComponent($('#fl-q').value.trim()));
  const tb = $('#fl-table tbody'); tb.replaceChildren();
  let total = 0;
  for (const f of files) {
    total += f.size || 0;
    const cb = el('input', { type: 'checkbox' }); cb.dataset.id = f.id;
    const exp = f.expiration > 0 ? (f.expiration * 1000 < Date.now() ? tag('expired', 'bad') : el('span', { text: when(new Date(f.expiration * 1000).toISOString()) })) : el('span', { class: 'muted', text: 'never' });
    tb.append(el('tr', {}, el('td', { class: 'cb' }, cb), el('td', {}, el('b', { text: f.name || '' }), f.copies > 1 ? chip(f.copies + ' copies', 'warn') : null),
      el('td', { class: 'mono', text: f.filename || '' }), el('td', { class: 'num', text: size(f.size) }), el('td', { text: f.submitter || '' }),
      el('td', { text: ago(f.submissiontime), title: when(f.submissiontime) }), el('td', { class: 'grow' }, (f.groupNames || []).map(g => chip(g))),
      el('td', { class: 'grow', text: f.missions || '' }), el('td', {}, exp),
      el('td', {}, el('a', { class: 'button small', href: '/api/files/' + f.id + '/download', text: 'Download' }))));
  }
  $('#fl-count').textContent = pl(files.length, 'data package', 'data packages') + ', ' + size(total) + (files.length >= 2000 ? ' (first 2000)' : '');
}
async function filesDelete() {
  const ids = $$('#fl-table tbody input:checked').map(c => Number(c.dataset.id));
  if (!ids.length) { dialog('Delete files', el('p', { text: 'Tick the files to delete first.' })); return; }
  const r = await cleanupFlow('files', { mode: 'ids', ids, skipMissions: false }, 'Delete ' + pl(ids.length, 'data package', 'data packages'));
  if (r) loadFiles();
}
async function filesExpire() {
  const ids = $$('#fl-table tbody input:checked').map(c => Number(c.dataset.id));
  if (!ids.length) { dialog('Set expiration', el('p', { text: 'Tick the files first.' })); return; }
  if (!await needMM()) return;
  const inp = el('input', { type: 'number', style: 'width:120px', placeholder: 'days' });
  let res = null;
  await dialog('Set expiration', [el('p', { text: 'TAK Server removes ' + (ids.length === 1 ? 'this file' : 'these ' + ids.length + ' files') + ' after this many days (blank = never):' }), inp],
    [{ text: 'Save', primary: true, action: async () => { try { res = await api('POST', '/api/files/expire', { ids, days: inp.value || 'never' }); return true; } catch (e) { showErrors('Not saved', e); return false; } } },
     { text: 'Cancel', value: false }]);
  if (res) { await doneDialog('Saved', res); loadFiles(); }
}

// ---------------- CoT ----------------

async function loadCot() {
  const r = await api('GET', '/api/cot/summary');
  const ch = $('#cot-chart'); ch.replaceChildren();
  const max = Math.max(1, ...r.months.map(m => m.n));
  for (const m of r.months) ch.append(el('div', { style: 'height:' + Math.max(2, 100 * m.n / max) + '%', title: m.month + ': ' + num(m.n) }));
  $('#cot-chart-l').replaceChildren(el('span', { text: r.months.length ? r.months[0].month : '' }), el('span', { text: r.months.length ? r.months[r.months.length - 1].month : '' }));
  const tb = $('#cot-types tbody'); tb.replaceChildren();
  for (const t of r.types) tb.append(el('tr', {}, el('td', { class: 'mono', text: t.cot_type }), el('td', { class: 'num', text: num(t.n) }), el('td', { text: ago(t.newest) })));
}
async function loadUids() {
  const rows = await api('GET', '/api/cot/uids');
  const tb = $('#cot-uids tbody'); tb.replaceChildren();
  for (const r of rows) tb.append(el('tr', {}, el('td', { text: r.callsign || '' }), el('td', { class: 'mono', text: r.uid }), el('td', { class: 'num', text: num(r.n) }), el('td', { text: ago(r.last) }),
    el('td', {}, el('button', { type: 'button', class: 'small', text: 'Use', onclick: () => { $('#ex-uid').value = r.uid; $('#ex-cs').value = ''; window.scrollTo(0, 0); } }))));
}
function exportCot(fmt) {
  const p = new URLSearchParams({ format: fmt });
  const add = (k, id) => { const v = $(id).value.trim(); if (v) p.set(k, v); };
  add('callsign', '#ex-cs'); add('uid', '#ex-uid'); add('type', '#ex-type'); add('start', '#ex-from'); add('end', '#ex-to');
  if ($('#ex-to').value) p.set('end', $('#ex-to').value + 'T23:59:59Z');
  location.href = '/api/cot/export?' + p.toString();
}

// ---------------- Maintenance ----------------

async function loadMaint() {
  const tk = $('#mt-tak'); tk.replaceChildren();
  if (B.caps.control) {
    tk.append(el('button', { type: 'button', text: 'Restart TAK Server', onclick: () => takControl('restart') }),
      el('button', { type: 'button', text: 'Start', onclick: () => takControl('start') }),
      el('button', { type: 'button', class: 'danger', text: 'Stop...', onclick: () => takControl('stop') }),
      el('span', { class: 'note inline', text: 'TDBM asks the host to restart the TAK Server service (or container). Devices reconnect by themselves.' }));
  } else tk.append(el('span', { class: 'note inline', text: 'The TAK control helper is not installed, so restart TAK Server on the server itself (sudo systemctl restart takserver, or docker restart takserver).' }));
  const r = await api('GET', '/api/activity');
  const tb = $('#mt-act tbody'); tb.replaceChildren();
  for (const q of r.queries.filter(x => !x.self)) {
    const btns = q.self || q.app === 'TDBM' ? [] : [el('button', { type: 'button', class: 'small', text: 'Cancel', title: 'Stop the query (the connection stays)', onclick: () => signalQuery(q, 'cancel') }),
      el('button', { type: 'button', class: 'small danger', text: 'End', title: 'Close the connection', onclick: () => signalQuery(q, 'terminate') })];
    tb.append(el('tr', {}, el('td', { text: q.pid }), el('td', { text: q.app || '' }), el('td', { text: (q.user || '') + (q.client ? ' @ ' + q.client : '') }),
      el('td', {}, tag(q.state || '', q.state === 'active' ? (q.seconds > 300 ? 'bad' : 'ok') : q.state === 'idle in transaction' ? 'warn' : 'muted')),
      el('td', { class: 'num', text: q.state === 'idle' ? '' : (q.seconds || 0) + ' s' }), el('td', { text: q.wait_event || '' }),
      el('td', { class: 'grow mono', text: q.query || '', title: q.query || '' }), el('td', {}, el('div', { class: 'btns' }, btns))));
  }
  $('#mt-locks').replaceChildren(r.locks.length ? el('div', { class: 'danger-note' }, el('b', { text: 'Waiting for locks: ' }),
    r.locks.map(l => 'PID ' + l.waiting_pid + ' waits for PID ' + l.blocking_pid + ' (' + (l.blocking_app || '?') + ')').join('; ')) : '');
  if (r.invalid.length) $('#mt-locks').append(el('div', { class: 'danger-note', text: 'Broken indexes: ' + r.invalid.map(i => i.index + ' on ' + i.table).join(', ') + '. REINDEX those tables.' }));
  const tt = $('#mt-tables tbody'); tt.replaceChildren();
  for (const t of r.tables) {
    const deadPct = t.live ? t.dead / t.live : 0;
    tt.append(el('tr', {}, el('td', { class: 'mono', text: t.name }), el('td', { class: 'num', text: num(t.live) }),
      el('td', { class: 'num' }, t.dead > 1000 && deadPct > 0.2 ? el('span', { class: 'warn-text', text: num(t.dead) }) : num(t.dead)),
      el('td', { class: 'num', text: size(t.total) }), el('td', { text: ago(t.last_autovacuum > t.last_vacuum || !t.last_vacuum ? t.last_autovacuum : t.last_vacuum) }),
      el('td', { text: ago(t.last_autoanalyze > t.last_analyze || !t.last_analyze ? t.last_autoanalyze : t.last_analyze) }),
      el('td', {}, el('div', { class: 'btns' }, el('button', { type: 'button', class: 'small', text: 'VACUUM', onclick: () => vacuum(t.name, false) }),
        el('button', { type: 'button', class: 'small', text: 'FULL...', onclick: () => vacuum(t.name, true) }),
        el('button', { type: 'button', class: 'small', text: 'REINDEX', onclick: () => reindex(t.name) })))));
  }
}
async function signalQuery(q, how) {
  if (!await needMM()) return;
  if (!await confirmBox(how === 'cancel' ? 'Cancel query' : 'End connection', (how === 'cancel' ? 'Stop this query from ' : 'Close this connection from ') + (q.app || q.user || '?') + '?\n\n' + (q.query || '').slice(0, 300), how === 'cancel' ? 'Cancel query' : 'End connection')) return;
  try { await api('POST', '/api/activity/' + q.pid + '/' + how); } catch (e) { showErrors('Not stopped', e); }
  loadMaint();
}
async function vacuum(table, full) {
  if (!await needMM()) return;
  let confirm = '';
  if (full) {
    const tc = typeConfirm('VACUUM FULL');
    const ok = await dialog('VACUUM FULL ' + table, [el('div', { class: 'danger-note', text: 'VACUUM FULL rewrites the whole table and LOCKS it while it runs: TAK Server waits for it (CoT is held up for big tables). It needs as much free disk as the table. Do it in a quiet hour.' }), tc],
      [{ text: 'Run', danger: true, action: () => tc.ok() ? true : false }, { text: 'Cancel', value: false }]);
    if (!ok) return;
    confirm = tc.input.value;
  }
  startJob(api('POST', '/api/vacuum', { table, full, confirm }), loadMaint);
}
async function reindex(table) { if (await needMM()) startJob(api('POST', '/api/reindex', { table }), loadMaint); }
async function takControl(action) {
  if (!await needMM()) return;
  let confirm = '';
  if (action === 'stop') {
    const tc = typeConfirm('STOP TAK');
    if (!await dialog('Stop TAK Server', [el('p', { text: 'Every device disconnects until TAK Server is started again.' }), tc], [{ text: 'Stop', danger: true, action: () => tc.ok() }, { text: 'Cancel', value: false }])) return;
    confirm = tc.input.value;
  } else if (!await confirmBox(action === 'restart' ? 'Restart TAK Server' : 'Start TAK Server', action === 'restart' ? 'Devices disconnect for a minute or two and reconnect by themselves.' : 'Start TAK Server?', action === 'restart' ? 'Restart' : 'Start')) return;
  startJob(api('POST', '/api/tak/' + action, { confirm }));
}

// ---------------- Fix-It ----------------

async function runFixit() {
  const list = $('#fx-list'); list.replaceChildren(el('li', {}, el('span', { class: 'spin' }), ' Checking...'));
  const r = await api('GET', '/api/fixit');
  list.replaceChildren();
  const order = { bad: 0, warn: 1, info: 2, ok: 3 };
  r.sort((a, b) => order[a.status] - order[b.status]);
  for (const c of r) list.append(el('li', { class: 'lv-' + c.status }, el('span', { class: 'dot ' + c.status }),
    el('div', { class: 't' }, el('b', { text: c.title }), el('div', { text: c.detail }), c.fix ? el('div', { class: 'muted', text: 'Fix: ' + c.fix }) : null),
    c.go && c.status !== 'ok' ? el('button', { type: 'button', class: 'small', text: 'Go', onclick: () => showTab(c.go) }) : null));
  try { const u = await api('GET', '/api/users'); $('#fx-users').replaceChildren(...u.users.filter(x => x.name).map(x => el('option', { value: x.name }))); } catch (_) {}
}
async function accessCheck() {
  try {
    const r = await api('POST', '/api/fixit/access', { user: $('#fx-user').value, mission: $('#fx-mission').value });
    const box = $('#fx-access');
    box.replaceChildren(el('p', {}, el('b', { text: r.user }), ' (' + r.source + ')' + (r.active ? '' : ' is DISABLED') + (r.admin ? ', TAK admin (sees every Data Sync)' : '') + '. Groups: ',
      r.groups.length ? r.groups.map(g => chip(g)) : el('span', { class: 'bad', text: 'none - this user sees nothing but public data' })),
    el('table', { class: 'list' }, el('thead', {}, el('tr', {}, ['Data Sync', 'Data Sync groups', 'Shared groups', 'Visible'].map(h => el('th', { text: h })))),
      el('tbody', {}, r.missions.map(m => el('tr', {}, el('td', { text: m.name }), el('td', {}, m.groups.map(g => chip(g))), el('td', {}, m.common.map(g => chip(g))),
        el('td', {}, m.visible ? tag('yes', 'ok') : tag('no: no shared group', 'bad'), m.password ? chip('needs password', 'warn') : null, m.inviteOnly ? chip('invite only', 'warn') : null))))));
  } catch (e) { showErrors('Check', e); }
}

// ---------------- SQL ----------------

let pendingSql = null;
async function loadSql() {
  if (loaded.sql) return;
  loaded.sql = true;
  const s = await api('GET', '/api/sql/saved');
  $('#sq-saved').replaceChildren(...s.map(q => el('button', { type: 'button', text: q.name, onclick: () => { $('#sq-text').value = q.sql; } })));
}
function showResult(r) {
  const t = $('#sq-result');
  t.tHead.replaceChildren(el('tr', {}, r.columns.map(c => el('th', { text: c }))));
  t.tBodies[0].replaceChildren(...r.rows.map(row => el('tr', {}, row.map(v => el('td', { class: 'mono', text: v === null ? 'NULL' : String(v) })))));
  $('#sq-info').textContent = (r.write ? pl(r.rowcount, 'row', 'rows') + ' changed (not committed yet)' : pl(r.rows.length, 'row', 'rows') + (r.more ? ' (first 1000)' : '')) + ' · ' + r.ms + ' ms';
}
async function runSql() {
  const write = $('#sq-expert').checked;
  if (write && !await needMM()) return;
  if (pendingSql) { dialog('Open change', el('p', { text: 'Commit or roll back the open change first.' })); return; }
  try {
    const r = await api('POST', '/api/sql/run', { sql: $('#sq-text').value, write });
    showResult(r);
    if (r.token) showPending(r);
  } catch (e) { showErrors('Query', e); }
}
function showPending(r) {
  pendingSql = r.token;
  const left = el('b', { text: '120' });
  const tc = typeConfirm('COMMIT', 'To keep it, type ');
  const box = el('div', { class: 'danger-note' }, el('b', { text: pl(r.rowcount, 'row', 'rows') + ' changed. ' }), 'Nothing is saved yet. It rolls back by itself in ', left, ' seconds.', tc,
    el('div', { class: 'btnrow' }, el('button', { type: 'button', class: 'primary', text: 'Commit', onclick: () => finishSql(true, tc) }), el('button', { type: 'button', text: 'Roll back', onclick: () => finishSql(false) })));
  $('#sq-pending').replaceChildren(box);
  let n = 120;
  const t = setInterval(() => { n--; left.textContent = n; if (n <= 0 || pendingSql !== r.token) { clearInterval(t); if (pendingSql === r.token) { pendingSql = null; $('#sq-pending').replaceChildren(el('div', { class: 'safe-note', text: 'Time is up: the change was rolled back.' })); } } }, 1000);
}
async function finishSql(commit, tc) {
  if (commit && !tc.ok()) { tc.input.focus(); return; }
  try {
    await api('POST', '/api/sql/finish', { token: pendingSql, commit, confirm: commit ? tc.input.value : '' });
    $('#sq-pending').replaceChildren(el('div', { class: 'safe-note', text: commit ? 'Committed.' : 'Rolled back: nothing changed.' }));
  } catch (e) { showErrors('SQL', e); $('#sq-pending').replaceChildren(); }
  pendingSql = null;
}

// ---------------- History ----------------

async function loadHistory() {
  const r = await api('GET', '/api/changes');
  $('#hi-undo').textContent = 'Undo copies: ' + pl(r.undo.tables, 'table', 'tables') + ', ' + size(r.undo.size) + ' in the database. They are removed after ' + r.undoDays + ' days.';
  const tb = $('#hi-table tbody'); tb.replaceChildren();
  if (!r.changes.length) tb.append(el('tr', {}, el('td', { colspan: 6, class: 'empty', text: 'No changes yet.' })));
  const cls = { done: 'ok', undone: 'info', expired: 'muted', 'before restore': 'muted', 'no undo': 'warn' };
  for (const c of r.changes) {
    const rows = Object.entries(c.summary || {}).filter(([, n]) => n).map(([t, n]) => num(n) + ' ' + t).join(', ') || ((c.extra || {}).directory ? 'directory' : '');
    tb.append(el('tr', {}, el('td', { text: when(c.time) }), el('td', { text: c.user }), el('td', { class: 'grow', text: c.title }), el('td', { class: 'grow', text: rows }),
      el('td', {}, tag(c.state, cls[c.state] || 'muted')),
      el('td', {}, c.state === 'done' ? el('button', { type: 'button', class: 'small', text: 'Undo...', onclick: async () => {
        if (await confirmBox('Undo', 'Put back what "' + c.title + '" changed?', 'Undo')) undoChange(c.id);
      } }) : null)));
  }
}
async function purgeUndo() {
  if (!await needMM()) return;
  const inp = el('input', { type: 'number', value: 7, style: 'width:80px' });
  let res = null;
  await dialog('Remove old undo copies', [el('p', {}, 'Remove the undo copies of changes older than ', inp, ' days. Those changes can no longer be undone.')],
    [{ text: 'Remove', danger: true, action: async () => { try { res = await api('POST', '/api/changes/purge', { days: inp.value }); return true; } catch (e) { showErrors('Not removed', e); return false; } } }, { text: 'Cancel', value: false }]);
  if (res) { dialog('Done', el('p', { text: res.removed + ' undo copies removed.' })); loadHistory(); }
}

// ---------------- Audit ----------------

async function loadAudit() {
  const rows = await api('GET', '/api/audit?q=' + encodeURIComponent($('#au-q').value.trim()));
  const tb = $('#au-table tbody'); tb.replaceChildren();
  for (const r of rows) tb.append(el('tr', {}, el('td', { text: when(r.time) }), el('td', { text: r.user }), el('td', { text: r.action }),
    el('td', { class: 'grow mono', text: r.detail ? JSON.stringify(r.detail).slice(0, 400) : '' })));
}

// ---------------- Settings ----------------

async function loadSettings() {
  const s = B.settings = await api('GET', '/api/settings');
  $('#st-mm').value = s.maintenanceMinutes; $('#st-undo').value = s.undoDays; $('#st-stale').value = s.staleDays;
  $('#st-restart').checked = s.restartTak; $('#st-restart').disabled = !B.caps.control;
  $('#st-restart-note').textContent = B.caps.control ? '' : '(the TAK control helper is not installed)';
  $('#st-prot').value = s.protected.join(', ');
  $('#st-admins').hidden = B.auth !== 'local';
  if (B.auth === 'local') {
    const names = await api('GET', '/api/admins');
    $('#st-admin-list tbody').replaceChildren(...names.map(n => el('tr', {}, el('td', { text: n + (n === B.user ? ' (you)' : '') }),
      el('td', {}, n === B.user ? null : el('button', { type: 'button', class: 'small danger', text: 'Remove', onclick: async () => {
        if (await confirmBox('Remove admin', 'Remove ' + n + '?', 'Remove') && await needMM()) { try { await api('DELETE', '/api/admins/' + encodeURIComponent(n)); } catch (e) { showErrors('Not removed', e); } loadSettings(); } } })))));
  }
}
async function saveSettings() {
  if (!await needMM()) return;
  try {
    B.settings = await api('PUT', '/api/settings', { maintenanceMinutes: $('#st-mm').value, undoDays: $('#st-undo').value, staleDays: $('#st-stale').value,
      restartTak: $('#st-restart').checked, protected: $('#st-prot').value.split(',').map(x => x.trim()).filter(Boolean) });
    dialog('Saved', el('p', { text: 'Settings saved.' }));
  } catch (e) { showErrors('Not saved', e); }
}

// ---------------- about ----------------

function about() {
  dialog('About TDBM', el('div', { class: 'about' }, el('img', { src: '/static/patch-420.png', alt: '' }),
    el('div', {}, el('div', { class: 'big', text: 'TDBM' }), el('div', { class: 'sub', text: 'TAK DATABASE MANAGER v' + B.version }), el('div', { class: 'muted', text: 'Build ' + (B.build || '?') }),
      el('p', { text: 'Backups, cleanup, users and groups, Data Sync and maintenance for a TAK Server database, built so nobody breaks it by accident: read-only until Maintenance Mode is on, every change previewed and confirmed, and an undo copy of everything it removes.' }),
      el('p', { text: 'Database: ' + (B.db.dbname || '?') + ' on ' + (B.db.host || '?') + ':' + (B.db.port || '') + (B.db.version ? ' (PostgreSQL ' + B.db.version.split(' ')[0] + ')' : '') }),
      el('p', { class: 'muted', text: 'License: GNU AGPL-3.0-or-later.' }))));
}

// ---------------- start ----------------

document.addEventListener('DOMContentLoaded', async () => {
  try { B = await api('GET', '/api/boot'); } catch (e) { document.body.append(errorList(e.errors || [e.message])); return; }
  $('#version').textContent = B.version;
  $('#version').title = 'Build ' + (B.build || '?');
  $('#user').textContent = B.user;
  $('#dbline').textContent = B.db.ok ? 'database ' + B.db.dbname + ' @ ' + B.db.host : 'database NOT REACHABLE';
  $('#logout-wrap').hidden = B.auth !== 'local';
  showSafety();
  mmTimer = setInterval(showSafety, 1000);
  setInterval(async () => { try { const b = await api('GET', '/api/boot'); B.maintenance = b.maintenance; showSafety(); } catch (_) {} }, 30000);
  $('#btn-mm').addEventListener('click', () => setMM(!mm()));
  $('#btn-about').addEventListener('click', about);
  $('#btn-logout').addEventListener('click', async () => { await api('POST', '/api/logout'); location.href = '/login'; });
  $$('#tabs button').forEach(b => b.addEventListener('click', () => showTab(b.dataset.tab)));
  $('#job-close').addEventListener('click', () => { $('#jobpanel').hidden = true; });
  $('#job-full').addEventListener('click', () => jobLog());
  // dashboard
  $('#dash-refresh').addEventListener('click', () => loadDash());
  // backups
  $('#bk-make').addEventListener('click', makeBackup);
  $('#bk-upload').addEventListener('change', e => uploadBackup(e.target.files[0]));
  $('#sch-every').addEventListener('change', () => { $('#sch-wd').hidden = $('#sch-every').value !== 'weekly'; });
  $('#sch-save').addEventListener('click', saveSchedule);
  // users & groups
  $$('.subtabs button').forEach(b => b.addEventListener('click', () => {
    $$('.subtabs button').forEach(x => x.classList.toggle('active', x === b));
    for (const s of ['u', 'g', 'd']) $('#sub-' + s).hidden = s !== b.dataset.sub;
    loadUsers().catch(e => showErrors('Could not load', e));
  }));
  $('#us-q').addEventListener('input', debounce(() => loadUserList(), 200));
  $('#us-f').addEventListener('change', () => loadUserList());
  $('#us-refresh').addEventListener('click', () => loadUserList(true));
  $('#gr-q').addEventListener('input', debounce(() => loadGroups(), 200));
  $('#gr-f').addEventListener('change', () => loadGroups());
  $('#gr-scan').addEventListener('click', () => startJob(api('POST', '/api/groups/scan'), () => loadGroups(true)));
  $('#gr-del').addEventListener('click', groupDelete);
  $('#dv-q').addEventListener('input', debounce(() => loadDevices(), 200));
  // missions / files
  $('#ms-q').addEventListener('input', debounce(() => loadMissions(), 200));
  $('#ms-f').addEventListener('change', () => loadMissions());
  $('#ms-del').addEventListener('click', () => { const c = $$('#ms-table tbody input:checked'); deleteMissions(c.map(x => Number(x.dataset.id)), c.map(x => x.dataset.name)); });
  $('#fl-search').addEventListener('click', () => loadFiles());
  $('#fl-q').addEventListener('keydown', e => { if (e.key === 'Enter') loadFiles(); });
  $('#fl-all').addEventListener('change', e => $$('#fl-table tbody input').forEach(c => { c.checked = e.target.checked; }));
  $('#fl-del').addEventListener('click', filesDelete);
  $('#fl-exp').addEventListener('click', filesExpire);
  // CoT
  $('#ex-kml').addEventListener('click', () => exportCot('kml'));
  $('#ex-csv').addEventListener('click', () => exportCot('csv'));
  $('#cot-uids-load').addEventListener('click', () => loadUids().catch(e => showErrors('Could not load', e)));
  // maintenance / fixit / sql / history / audit / settings
  $('#mt-refresh').addEventListener('click', () => loadMaint());
  $('#mt-vac-all').addEventListener('click', async () => { if (await needMM()) startJob(api('POST', '/api/vacuum', {}), loadMaint); });
  $('#fx-run').addEventListener('click', () => runFixit().catch(e => showErrors('Fix-It', e)));
  $('#fx-check').addEventListener('click', accessCheck);
  $('#sq-run').addEventListener('click', runSql);
  $('#sq-text').addEventListener('keydown', e => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) runSql(); });
  $('#sq-expert').addEventListener('change', e => { $('#sq-run').textContent = e.target.checked ? 'Run (Expert: may change data)' : 'Run (read only)'; $('#sq-run').className = e.target.checked ? 'danger' : 'primary'; });
  $('#hi-purge').addEventListener('click', purgeUndo);
  $('#au-search').addEventListener('click', () => loadAudit());
  $('#au-q').addEventListener('keydown', e => { if (e.key === 'Enter') loadAudit(); });
  $('#st-save').addEventListener('click', saveSettings);
  $('#st-add').addEventListener('click', async () => { if (!await needMM()) return; try { await api('POST', '/api/admins', { user: $('#st-new-user').value, password: $('#st-new-pw').value }); $('#st-new-user').value = ''; $('#st-new-pw').value = ''; loadSettings(); } catch (e) { showErrors('Not added', e); } });
  $('#st-pw').addEventListener('click', async () => { try { await api('POST', '/api/admins/password', { password: $('#st-my-pw').value }); $('#st-my-pw').value = ''; dialog('Saved', el('p', { text: 'Password changed.' })); } catch (e) { showErrors('Not changed', e); } });
  if (B.busy) watchJob(B.busy.id);
  showTab('dash');
});
