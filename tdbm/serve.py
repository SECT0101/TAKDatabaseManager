# SPDX-License-Identifier: AGPL-3.0-or-later
"""Starts TDBM in the container.

Behind Caddy (no TDBM_TLS): gunicorn on TDBM_BIND (127.0.0.1), as before.
Own HTTPS (TDBM_TLS=1): gunicorn on a socket file inside the container, which nothing outside the
container can reach, and the front door (frontdoor.py) on TDBM_BIND in front of it. If either stops,
the container stops and Docker starts it again.
"""
import os
import signal
import subprocess
import sys
import threading

SOCKET = '/tmp/tdbm.sock'


def gunicorn_cmd(bind):
    return [sys.executable, '-m', 'gunicorn', '--no-control-socket', '--bind', bind, '--workers', '1',
            '--threads', '8', '--timeout', '3600', '--worker-tmp-dir', '/dev/shm', '--access-logfile', '-',
            'tdbm.web:create_app()']


def main():
    bind = os.environ.get('TDBM_BIND', '127.0.0.1:8098')
    if not os.environ.get('TDBM_TLS'):
        os.execvp(sys.executable, gunicorn_cmd(bind))
    env = dict(os.environ, TDBM_BEHIND_PROXY='1')
    try:
        os.unlink(SOCKET)
    except FileNotFoundError:
        pass
    app = subprocess.Popen(gunicorn_cmd('unix:' + SOCKET), env=env)

    def watch():
        app.wait()
        os._exit(1)   # the app stopped: stop the container so Docker restarts it
    threading.Thread(target=watch, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: (app.terminate(), os._exit(0)))
    from .frontdoor import run
    try:
        run(bind, SOCKET)
    finally:
        app.terminate()


if __name__ == '__main__':
    main()
