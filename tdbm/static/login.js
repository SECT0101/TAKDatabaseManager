// SPDX-License-Identifier: AGPL-3.0-or-later
'use strict';
document.addEventListener('DOMContentLoaded', () => {
  const f = document.getElementById('login'), err = document.getElementById('err');
  f.addEventListener('submit', async e => {
    e.preventDefault();
    err.hidden = true;
    const btn = f.querySelector('button'); btn.disabled = true;
    try {
      const r = await fetch('/api/login', { method: 'POST', credentials: 'same-origin',
        headers: { 'X-TDBM': '1', 'Content-Type': 'application/json' },
        body: JSON.stringify({ user: document.getElementById('user').value, password: document.getElementById('password').value }) });
      if (r.ok) { location.href = '/'; return; }
      const b = await r.json().catch(() => ({}));
      err.textContent = (b.errors || ['Sign-in failed.']).join(' '); err.hidden = false;
    } catch (_) { err.textContent = 'No connection to the server.'; err.hidden = false; }
    btn.disabled = false;
  });
});
