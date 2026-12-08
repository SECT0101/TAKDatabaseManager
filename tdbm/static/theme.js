// SPDX-License-Identifier: AGPL-3.0-or-later
// Day / Night / Auto theme. Loaded in <head> so the page never flashes the wrong colors.
// Auto follows the device's light/dark setting and changes with it. The choice is kept per browser.
(function () {
  var KEY = 'tdbm.theme', mode = 'auto', mq = null;
  try { mode = localStorage.getItem(KEY) || 'auto'; if (['auto', 'day', 'night'].indexOf(mode) < 0) mode = 'auto'; } catch (e) {}
  try { mq = window.matchMedia('(prefers-color-scheme: dark)'); } catch (e) {}
  function apply() {
    var night = mode === 'night' || (mode === 'auto' && mq && mq.matches);
    document.documentElement.setAttribute('data-theme', night ? 'night' : 'day');
    document.documentElement.setAttribute('data-theme-mode', mode);
    var ss = document.querySelectorAll('[data-theme-select]');
    for (var i = 0; i < ss.length; i++) ss[i].value = mode;
  }
  window.tdbmTheme = {
    get: function () { return mode; },
    set: function (m) { mode = m; try { localStorage.setItem(KEY, m); } catch (e) {} apply(); },
    next: function () { this.set({ auto: 'day', day: 'night', night: 'auto' }[mode] || 'auto'); },
    apply: apply
  };
  if (mq) { try { mq.addEventListener('change', apply); } catch (e) { try { mq.addListener(apply); } catch (e2) {} } }
  apply();
  document.addEventListener('DOMContentLoaded', function () {
    apply();
    var ss = document.querySelectorAll('[data-theme-select]');
    for (var i = 0; i < ss.length; i++) ss[i].addEventListener('change', function () { window.tdbmTheme.set(this.value); });
  });
})();
