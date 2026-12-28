#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The lines infra-TAK's app.py needs for the TAK Database Manager module.

    python3 infratak_hooks.py apply|remove|state <app.py> [<result>]

infra-TAK's modules guide (docs/MODULE-DEVELOPMENT.md) names what a module needs in app.py itself: its Marketplace card,
its sidebar entry, its web address, its sign-in, its version, its page and its place in the full uninstall. This adds
them as blocks between marker lines, so they can be found and taken out again, and other modules' lines don't matter.
Each block goes in front of one line infra-TAK already has. If one of those lines isn't there exactly once, nothing is
written. state prints "in", "out", or "old" (an older version's lines).
"""
import ast
import re
import sys

BEGIN, END = '# >>> TAK Database Manager (Marketplace module)', '# <<< TAK Database Manager'

# (the function the line is in, or None for the file's own level; the line the block goes in front of; the block)
HOOKS = [
    ('_detect_modules_uncached', "    modules['netbird'] = {", '''
    _tdbm_desc = mod_registry.MODULES.get('tdbm')
    if _tdbm_desc:
        try:
            _tdbm_state = _tdbm_desc['detect'](mod_registry.get_ctx())
        except Exception:
            _tdbm_state = {}
        modules['tdbm'] = {'name': _tdbm_desc['name'],
            'installed': bool(_tdbm_state.get('installed')), 'running': bool(_tdbm_state.get('running')),
            'description': _tdbm_desc['description'], 'icon': _tdbm_desc['icon'],
            'icon_url': _tdbm_desc.get('icon_url'), 'icon_data': _tdbm_desc.get('icon_data'),
            'route': _tdbm_desc['route'], 'priority': _tdbm_desc['priority'], 'conflicts': [],
            'requires_modules': list(_tdbm_desc.get('requires_modules') or [])}
'''),
    ('render_sidebar', "    nr = modules.get('nodered', {})", '''
    if modules.get('tdbm', {}).get('installed'):
        parts.append(link('/tdbm', '<img src="/static/logos/tdbm-logo.png" alt="" class="nav-icon" style="height:22px;width:22px;object-fit:contain;display:block"><span>Database Manager</span>', 'Database Manager'))
'''),
    ('generate_caddyfile', "    atlas_mod = modules.get('atlas', {})", '''
    if modules.get('tdbm', {}).get('installed'):
        # Authentik is the only sign-in: forward_auth hands the app X-Authentik-Username, and X-TDBM-Proxy-Key
        # proves to it that Caddy sent the request. Both are stripped from what the browser sent. Without
        # Authentik (or without the secret) the address answers 503: never published bare.
        _tdbm_host = sd.get('tdbm') or _get_service_domain(settings, 'tdbm')
        _tdbm_token = _tdbm_proxy_token(settings) if ak else ''
        lines.append("# TAK Database Manager")
        lines.append(f"{_tdbm_host} {{")
        if _tdbm_token:
            lines.append("    route {")
            lines.append(f"        {_CADDY_STRIP_AUTHENTIK_HEADERS}")
            lines.append("        request_header -X-TDBM-Proxy-Key")
            _emit_outpost_callback_rescue(f"{_pub_url(_tdbm_host, settings)}/")
            lines.append(f"        reverse_proxy /outpost.goauthentik.io/* {ak_up}")
            lines.extend(_caddy_forward_auth_lines(ak_up, "        ", 'X-Authentik-Username', app=_fa_app(_tdbm_host)))
            lines.append(f"        request_header X-TDBM-Proxy-Key {_tdbm_token}")
            lines.append("        reverse_proxy 127.0.0.1:8098 {")
            lines.append("            transport http {")
            lines.append("                read_timeout 2h")
            lines.append("                write_timeout 2h")
            lines.append("            }")
            lines.append("        }")
            lines.append("    }")
            lines.append("    request_body {")          # a backup file can be large
            lines.append("        max_size 50GB")
            lines.append("    }")
        else:
            lines.append('    respond "TAK Database Manager needs Authentik in front of it." 503')
        lines.append("}")
        lines.append("")
        _emit_alias_redirect(_get_service_alias(settings, 'tdbm'), _tdbm_host)
'''),
    ('get_all_module_versions', "    if modules.get('fail2ban', {}).get('installed'):", '''
    if modules.get('tdbm', {}).get('installed'):
        _set('tdbm', lambda: mod_registry.tdbm.get_version_info(mod_registry.get_ctx()))
'''),
    ('run_full_uninstall', "        # 1c. TAK Simulator", '''
        if mod_registry.MODULES.get('tdbm') and load_settings().get('tdbm_enabled'):
            plog("━━━ TAK Database Manager ━━━")
            try:
                mod_registry.uninstall_module('tdbm', log_fn=plog)
                plog("✓ TAK Database Manager removed")
            except Exception as e:
                plog(f"⚠ TAK Database Manager removal error (non-fatal): {e}")
'''),
    (None, "_registry_loaded = mod_registry.load_all(_MODULE_CTX)", '''
SERVICE_DOMAIN_DEFAULTS['tdbm'] = 'db'
_CADDY_PROXY_AUTH_FILES['tdbm'] = 'infratak-proxy-auth-tdbm'


def _tdbm_proxy_token(settings):
    """What generate_caddyfile() writes after `X-TDBM-Proxy-Key` on the TAK Database Manager site, or '' when there is no secret
    to send. The value is the module's `tdbm_proxy_secret`. On the private layout the Caddyfile holds `{file.<path>}`,
    and the value file is written here, before the Caddyfile that names it is loaded, as `_atlas_device_proxy_token`
    does."""
    value = ((settings or {}).get('tdbm_proxy_secret') or '').strip()
    if not _PROXY_AUTH_VALUE_RE.match(value):
        return ''
    try:
        if not _caddy_private():
            return value
        if _caddy_read_proxy_auth_file('tdbm') != value:
            _caddy_write_proxy_auth_file('tdbm', value)
            if _caddy_read_proxy_auth_file('tdbm') != value:
                raise RuntimeError('the value file does not hold the value after the write')
        return _caddy_proxy_auth_token('tdbm', value)
    except Exception as e:
        print('Caddy: TAK Database Manager NOT published, the file for its sign-in header could not be set up (%s)'
              % str(e)[:160], flush=True)
        return ''


def _ensure_authentik_tdbm_app(fqdn, ak_token, plog=None, settings=None):
    """TAK Database Manager proxy provider + application in Authentik, added to the embedded outpost. Same pattern as
    MeshRelay; Caddy forward_auth protects the site. Then the access policies, which keep an application that isn't on
    infra-TAK's list for users to the admins."""
    if not fqdn or not ak_token:
        return False
    def log(msg):
        if plog:
            plog(msg)
    import urllib.parse as _urlparse
    import urllib.request as _urlreq
    _ak_headers = {'Authorization': f'Bearer {ak_token}', 'Content-Type': 'application/json'}
    _ak_url = _get_authentik_api_url(settings) if settings else 'http://127.0.0.1:9090'

    def api(path, data=None, method='GET'):
        req = _urlreq.Request(f'{_ak_url}/api/v3/{path}', headers=_ak_headers, method=method,
                              data=json.dumps(data).encode() if data is not None else None)
        return json.loads(_urlreq.urlopen(req, timeout=10).read().decode() or '{}')
    try:
        flows = api('flows/instances/?designation=authorization&ordering=slug')['results']
        flow_pk = next((f['pk'] for f in flows if 'implicit' in f.get('slug', '')), flows[0]['pk'] if flows else None)
        flows = api('flows/instances/?designation=invalidation')['results']
        inv_flow_pk = next((f['pk'] for f in flows if 'provider' not in f.get('slug', '')), flows[0]['pk'] if flows else None)
        if not flow_pk or not inv_flow_pk:
            log("  ⚠ No authorization/invalidation flow in Authentik")
            return False
        site = _get_service_domain(settings, 'tdbm') if settings else f'db.{fqdn}'
        name, base = 'TDBM Proxy', fqdn.split(':')[0]
        body = {'name': name, 'authorization_flow': flow_pk, 'invalidation_flow': inv_flow_pk,
                'external_host': f'https://{_pub_hostport(site)}', 'mode': 'forward_single',
                # a browser drops a cookie for a domain the site isn't in, so an address outside it has none set
                'cookie_domain': f'.{base}' if site.split(':')[0].endswith(f'.{base}') else ''}
        found = [p for p in api('providers/proxy/?search=' + _urlparse.quote(name))['results'] if p.get('name') == name]
        if found:
            provider_pk = found[0]['pk']
            api(f'providers/proxy/{provider_pk}/', {**body, 'access_token_validity': _proxy_session_validity_to_write(
                found[0].get('access_token_validity'))}, 'PATCH')
            log("  ✓ Proxy provider already exists (updated)")
        else:
            provider_pk = api('providers/proxy/', {**body, 'access_token_validity': _PROXY_SESSION_VALIDITY}, 'POST')['pk']
            log("  ✓ Proxy provider created")
        try:
            api('core/applications/', {'name': 'TDBM', 'slug': 'tdbm', 'provider': provider_pk,
                                       'open_in_new_tab': True}, 'POST')
            log("  ✓ Application 'TDBM' created")
        except Exception as e:
            if getattr(e, 'code', None) != 400:
                raise
            api('core/applications/tdbm/', {'provider': provider_pk}, 'PATCH')
            log("  ✓ Application 'TDBM' updated")
        _outpost_add_providers_safe(_ak_url, _ak_headers, [provider_pk], plog=log)
        _ensure_app_access_policies(_ak_url, _ak_headers, plog=log)
        return True
    except Exception as e:
        log(f"  ⚠ Authentik setup error: {str(e)[:200]}")
        return False


@app.route('/tdbm')
@login_required
def tdbm_page():
    """TAK Database Manager page (modules/tdbm.py)."""
    from flask import abort, make_response
    if not mod_registry.MODULES.get('tdbm'):
        abort(404)
    settings = load_settings()
    modules = detect_modules()
    state = modules.get('tdbm', {})
    host = _get_service_domain(settings, 'tdbm')
    vinfo = mod_registry.tdbm.get_version_info(mod_registry.get_ctx()) if state.get('installed') else {}
    r = make_response(render_template('tdbm.html', settings=settings, modules=modules, mod=state, mod_vinfo=vinfo,
                                      mod_url=(f'https://{_pub_hostport(host)}' if host else ''),
                                      fqdn=settings.get('fqdn', ''), version=VERSION,
                                      deploying=mod_registry.job_state('tdbm').get('running', False)))
    r.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate'
    return r


_MODULE_CTX.setdefault('_get_tak_cert_password', _get_tak_cert_password)
_MODULE_CTX.setdefault('_tak_is_container', _tak_is_container)
_MODULE_CTX['_ensure_authentik_tdbm_app'] = _ensure_authentik_tdbm_app
'''),
]


OURS = re.compile(r'(?m)^[ ]*%s\n(?:.*\n)*?[ ]*%s\n' % (re.escape(BEGIN), re.escape(END)))


def marked(line, block):
    indent = line[:len(line) - len(line.lstrip())]
    return f'{indent}{BEGIN}{block}{indent}{END}\n'


def remove(text):
    return OURS.sub('', text)


def current(text):
    """Whether these very blocks are in the file already."""
    return sorted(OURS.findall(text)) == sorted(marked(line, block) for _, line, block in HOOKS)


def apply(text):
    if current(text):
        return text
    text = remove(text)
    if BEGIN in text or END in text:
        raise SystemExit('app.py has only half of this module\'s lines in it')
    for function, line, block in HOOKS:
        start, stop = 0, len(text)
        if function:
            m = re.search(r'(?m)^def %s\(' % function, text)
            if not m:
                raise SystemExit(f'app.py has no {function}()')
            start = m.end()
            after = re.search(r'(?m)^\S', text[text.index('\n', start) + 1:])
            stop = text.index('\n', start) + 1 + after.start() if after else stop
        found = [m.start() for m in re.finditer(r'(?m)^' + re.escape(line), text[start:stop])]
        if len(found) != 1:
            raise SystemExit(f'app.py has the line "{line.strip()}" {len(found)} times{" in " + function if function else ""}')
        at = start + found[0]
        text = text[:at] + marked(line, block) + text[at:]
    ast.parse(text)
    return text


def main():
    if len(sys.argv) not in (3, 4) or sys.argv[1] not in ('apply', 'remove', 'state'):
        raise SystemExit(__doc__)
    with open(sys.argv[2], encoding='utf-8', newline='') as fh:
        text = fh.read()
    if sys.argv[1] == 'state':
        print('out' if BEGIN not in text else 'in' if current(text) else 'old')
        return
    text = apply(text) if sys.argv[1] == 'apply' else remove(text)
    with open(sys.argv[3] if len(sys.argv) == 4 else sys.argv[2], 'w', encoding='utf-8', newline='') as fh:
        fh.write(text)


if __name__ == '__main__':
    main()
