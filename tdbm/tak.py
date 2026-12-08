# SPDX-License-Identifier: AGPL-3.0-or-later
"""TAK Server itself (not its database): config files, its admin API, and starting/stopping it.

Read only, mounted from the host:
    /tak/CoreConfig.xml, /tak/certs/files (admin.p12 + trust stores),
    /tak/UserAuthenticationFile.xml (written only for group changes), /tak/retention/retention-policy.yml
The admin API (port 8443, admin.p12) is used to make TAK Server re-read a user's groups and to
fetch or delete missions the way TAK Server does it itself.

Stopping/starting TAK Server goes through the host helper the installer sets up (tdbm-takctl):
TDBM writes /data/ctl/request with one word (stop/start/restart/status) and the helper, running
on the host, runs `systemctl <word> takserver` (or `docker <word> takserver`) and answers in
/data/ctl/result. Nothing else can be asked of it.
"""
import glob
import json
import os
import re
import socket
import ssl
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import pkcs12 as _p12


class TakError(Exception):
    pass


class TakServer:
    def __init__(self, base='/tak', cert_password='', api_host='127.0.0.1', ctl_dir='/data/ctl', ctl_enabled=False,
                 admin_cert='admin.p12'):
        self.base = base
        self.files_dir = os.path.join(base, 'certs', 'files')
        self.coreconfig = os.path.join(base, 'CoreConfig.xml')
        self.cert_password = cert_password or ''
        self.api_host = api_host
        self.admin_cert = admin_cert
        self.ctl_dir = ctl_dir
        self.ctl_enabled = ctl_enabled

    # ---------------- files ----------------

    def ports(self):
        out = {}
        try:
            root = ET.parse(self.coreconfig).getroot()
        except (OSError, ET.ParseError):
            return out
        for el in root.iter():
            tag = el.tag.rsplit('}', 1)[-1]
            port = el.get('port')
            if not port or not port.isdigit():
                continue
            if tag == 'input':
                proto = (el.get('protocol') or '').lower()
                if proto in ('tls', 'ssl'):
                    out.setdefault('ssl', int(port))
            elif tag == 'connector':
                if (el.get('clientAuth') or '').lower() == 'false':
                    out.setdefault('enroll', int(port))
                elif (el.get('useFederationTruststore') or '').lower() != 'true':
                    out.setdefault('https', int(port))
        return out

    def auth_mode(self):
        try:
            txt = open(self.coreconfig, encoding='utf-8').read()
        except OSError:
            return ''
        m = re.search(r'<auth[^>]*default="([^"]+)"', txt)
        return (m.group(1) if m else '').lower()

    def retention(self):
        """{'cot': seconds or None, ...} from TAK Server's retention policy (TAK's Web Admin owns it)."""
        for p in (os.path.join(self.base, 'retention', 'retention-policy.yml'),
                  os.path.join(self.base, 'conf', 'retention', 'retention-policy.yml')):
            try:
                txt = open(p, encoding='utf-8').read()
            except OSError:
                continue
            out = {}
            blk = txt.split('dataRetentionMap:', 1)
            for m in re.finditer(r'^\s+([A-Za-z_]+):\s*(\S+)\s*$', blk[1] if len(blk) > 1 else txt, re.M):
                v = m.group(2)
                out[m.group(1)] = int(v) if v.isdigit() else None
            return {'found': True, 'map': out}
        return {'found': False, 'map': {}}

    def version(self):
        for p in (os.path.join(self.base, 'version.txt'),):
            try:
                return open(p, encoding='utf-8').read().strip()
            except OSError:
                pass
        return ''

    @property
    def can_api(self):
        return os.path.isfile(os.path.join(self.files_dir, self.admin_cert)) and bool(self.cert_password)

    # ---------------- admin API ----------------

    def _context(self):
        with open(os.path.join(self.files_dir, self.admin_cert), 'rb') as f:
            key, cert, extra = _p12.load_key_and_certificates(f.read(), self.cert_password.encode())
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        cas = []
        for ts in glob.glob(os.path.join(self.files_dir, 'truststore-*.p12')):
            try:
                with open(ts, 'rb') as f:
                    _, c, more = _p12.load_key_and_certificates(f.read(), self.cert_password.encode())
                cas += ([c] if c else []) + list(more or [])
            except Exception:
                pass
        cas += list(extra or [])
        if cas:
            ctx.load_verify_locations(cadata=''.join(c.public_bytes(serialization.Encoding.PEM).decode() for c in cas))
            ctx.verify_mode = ssl.CERT_REQUIRED
        else:
            ctx.verify_mode = ssl.CERT_NONE
        with tempfile.TemporaryDirectory() as d:
            cp, kp = os.path.join(d, 'c.pem'), os.path.join(d, 'k.pem')
            with open(cp, 'wb') as f:
                f.write(cert.public_bytes(serialization.Encoding.PEM))
            with open(kp, 'wb') as f:
                f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
            ctx.load_cert_chain(cp, kp)
        return ctx

    def call(self, method, path, data=None, headers=None, timeout=60):
        if not self.can_api:
            raise TakError('TDBM has no TAK Server admin certificate (admin.p12 and its password).')
        url = 'https://%s:%d%s' % (self.api_host, self.ports().get('https', 8443), path)
        req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, context=self._context(), timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except (OSError, ssl.SSLError) as e:
            raise TakError('TAK Server is not answering on its admin port: %s' % e)

    def up(self):
        """True / False / None (cannot tell)."""
        if self.can_api:
            try:
                st, body = self.call('GET', '/Marti/api/version', timeout=6)
                return st < 500
            except TakError:
                return False
            except Exception:
                return None
        port = self.ports().get('https', 8443)
        try:
            with socket.create_connection((self.api_host, port), timeout=4):
                return True
        except OSError:
            return False

    def api_version(self):
        try:
            st, body = self.call('GET', '/Marti/api/version', timeout=6)
            return body.decode('utf-8', 'replace').strip()[:80] if st < 300 else ''
        except Exception:
            return ''

    def reauth(self, names):
        """Ask TAK Server to look these users up again (as TAK Portal does after a group change)."""
        names = [n for n in names if n]
        if not names or not self.can_api:
            return False
        try:
            st, _ = self.call('POST', '/Marti/api/groups/update', json.dumps(names).encode(),
                              {'Content-Type': 'application/json'}, timeout=60)
            return st < 300
        except TakError:
            return False

    def mission_archive(self, name):
        """The mission as a TAK data package (zip bytes), made by TAK Server, or raises TakError."""
        st, body = self.call('GET', '/Marti/api/missions/%s/archive' % urllib.parse.quote(name, safe=''), timeout=300)
        if st >= 300 or not body.startswith(b'PK'):
            raise TakError('TAK Server could not export the Data Sync (HTTP %d).' % st)
        return body

    def delete_mission(self, name):
        st, body = self.call('DELETE', '/Marti/api/missions/%s?creatorUid=TDBM&deepDelete=false'
                             % urllib.parse.quote(name, safe=''), timeout=120)
        if st >= 300:
            raise TakError('TAK Server did not delete the Data Sync (HTTP %d).' % st)

    def connected(self):
        """Devices connected right now: [{'cn','callsign','uid','groups'}] (empty if TAK cannot be asked)."""
        try:
            st, body = self.call('GET', '/Marti/api/subscriptions/all', timeout=20)
        except TakError:
            return None
        if st >= 300:
            return None
        data = json.loads(body.decode('utf-8') or '{}')
        out = []
        for s in (data.get('data') if isinstance(data, dict) else data) or []:
            if not isinstance(s, dict):
                continue
            m = re.search(r'(?:^|,)\s*CN=([^,]+)', s.get('dn') or '', re.I)
            out.append({'cn': (m.group(1) if m else (s.get('username') or '')).strip(), 'callsign': s.get('callsign') or '',
                        'uid': s.get('clientUid') or '',
                        'groups': sorted({g.get('name') for g in s.get('groups') or [] if isinstance(g, dict) and g.get('name')})})
        return out

    # ---------------- start / stop (host helper) ----------------

    def control(self, action, wait=240, say=None):
        """Ask the host helper to stop/start/restart TAK Server. Returns the helper's output."""
        if action not in ('stop', 'start', 'restart', 'status'):
            raise TakError('Not an action: %s' % action)
        if not self.ctl_enabled:
            raise TakError('TDBM cannot start or stop TAK Server on this server (the helper was not installed).')
        rid = uuid.uuid4().hex
        res = os.path.join(self.ctl_dir, 'result')
        req = os.path.join(self.ctl_dir, 'request')
        try:
            os.unlink(res)
        except OSError:
            pass
        with open(req + '.tmp', 'w') as f:
            f.write('%s %s\n' % (action, rid))
        os.replace(req + '.tmp', req)
        end = time.time() + wait
        while time.time() < end:
            try:
                with open(res, encoding='utf-8') as f:
                    txt = f.read()
                first, _, rest = txt.partition('\n')
                parts = first.split()
                if len(parts) >= 2 and parts[0] == rid:
                    if parts[1] != '0':
                        raise TakError('TAK Server did not %s: %s' % (action, rest.strip()[:300]))
                    return rest.strip()
            except FileNotFoundError:
                pass
            time.sleep(1)
        raise TakError('No answer from the TAK control helper within %d seconds (is tdbm-takctl.path running?).' % wait)

    def wait_up(self, seconds=420, say=None):
        end, n = time.time() + seconds, 0
        while time.time() < end:
            if self.up():
                return True
            n += 1
            if say and n % 6 == 0:
                say('  ... still waiting for TAK Server (%d s)' % int(seconds - (end - time.time())))
            time.sleep(5)
        return False
