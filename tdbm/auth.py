# SPDX-License-Identifier: AGPL-3.0-or-later
"""TDBM's own admin accounts, used when the server has no Authentik.

Passwords are stored as scrypt hashes in <data>/admins.json (mode 600). Sign-in failures are
counted per user name and address, and per address: 5 failures lock that name for that address,
20 failures lock the address, each for 15 minutes (so nobody can lock an admin out from elsewhere).
"""
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import threading
import time

NAME_RE = re.compile(r'^[A-Za-z0-9._@-]{2,64}$')
MIN_PASSWORD = 10
LOCKED = 'Too many failed sign-ins. Try again in 15 minutes.'
_N, _R, _P = 2 ** 14, 8, 1
_lock = threading.Lock()


def client_key(addr):
    """Who a wrong try counts against: the IPv4 address, or the IPv6 /64 network (one home or phone
    gets a whole /64, so counting single IPv6 addresses would be easy to dodge)."""
    try:
        ip = ipaddress.ip_address((addr or '').split('%')[0])
    except ValueError:
        return addr or '?'
    if ip.version == 6 and ip.ipv4_mapped:
        return str(ip.ipv4_mapped)
    if ip.version == 6:
        return str(ipaddress.ip_network('%s/64' % ip, strict=False))
    return str(ip)


def hash_password(pw):
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return 'scrypt$%d$%d$%d$%s$%s' % (_N, _R, _P, salt.hex(), h.hex())


def check_password(pw, stored):
    try:
        _, n, r, p, salt, h = stored.split('$')
        got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(got.hex(), h)
    except Exception:
        return False


def password_problem(pw):
    if len(pw or '') < MIN_PASSWORD:
        return 'Use a password of at least %d characters.' % MIN_PASSWORD
    return None


class Admins:
    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, 'admins.json')
        self._fails = {}

    def _load(self):
        try:
            with open(self.path, encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self, d):
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(d, f, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def names(self):
        return sorted(self._load(), key=str.lower)

    def add(self, name, pw):
        if not NAME_RE.match(name or ''):
            raise ValueError('User names are 2-64 letters, digits, dots, dashes, underscores or @.')
        prob = password_problem(pw)
        if prob:
            raise ValueError(prob)
        with _lock:
            d = self._load()
            if name in d:
                raise ValueError('That admin already exists.')
            d[name] = {'hash': hash_password(pw), 'created': int(time.time())}
            self._save(d)

    def set_password(self, name, pw):
        prob = password_problem(pw)
        if prob:
            raise ValueError(prob)
        with _lock:
            d = self._load()
            if name not in d:
                raise ValueError('No such admin.')
            d[name]['hash'] = hash_password(pw)
            d[name]['changed'] = int(time.time())
            self._save(d)

    def remove(self, name):
        with _lock:
            d = self._load()
            if name in d and len(d) > 1:
                del d[name]
                self._save(d)
                return True
            return False

    # ---------------- sign-in ----------------

    def _locked(self, key):
        n, until, _ = self._fails.get(key, (0, 0, 0))
        return until > time.time()

    def _fail(self, key):
        now = time.time()
        if len(self._fails) > 20000:   # keep the table small
            self._fails = {k: v for k, v in self._fails.items() if v[1] > now or v[2] > now - 900}
        n, until, _ = self._fails.get(key, (0, 0, 0))
        n += 1
        limit = 20 if key.startswith('a:') else 5
        self._fails[key] = (0, now + 900, now) if n >= limit else (n, 0, now)

    @staticmethod
    def wrong(msg):
        """Whether login() checked the password (False: that name or address is locked out)."""
        return msg != LOCKED

    def login(self, name, pw, addr):
        """Returns (ok, message)."""
        # a name is locked only for the address that guessed wrong, so nobody can lock an admin out
        # from elsewhere; an address that keeps guessing (any names) is locked too
        a = client_key(addr)
        keys = ('n:%s|%s' % ((name or '').lower(), a), 'a:' + a)
        if any(self._locked(k) for k in keys):
            return False, LOCKED
        rec = self._load().get(name or '')
        # check a hash even for unknown names, so timing does not tell which names exist
        ok = check_password(pw or '', rec['hash'] if rec else hash_password('x'))
        if ok and rec:
            for k in keys:
                self._fails.pop(k, None)
            return True, ''
        for k in keys:
            self._fail(k)
        return False, 'Wrong user name or password.'
