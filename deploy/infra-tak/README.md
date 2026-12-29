# infra-TAK Marketplace edition

These files let the [infra-TAK](https://github.com/takwerx/infra-TAK) console deploy TAK Database Manager (TDBM) from its Marketplace, the way it deploys Node-RED. They follow infra-TAK's guide for module authors (`docs/MODULE-DEVELOPMENT.md` in that project).

The module isn't part of infra-TAK. `install-tdbm-infratak-1.0.7.sh` adds it to infra-TAK's console. It was tried on infra-TAK 10.5.1-alpha and 10.5.2-alpha.

## What the module does

- **Deploy:** fetches this repository at a pinned release (tag and commit), sets the app up for the server, builds its container and publishes it at `db.<your domain>`. If any step fails, nothing is left published.
- **Signing in:** Authentik is the only sign-in, for infra-TAK's admins. After Authentik lets someone through, Caddy adds a secret to the request (`X-TDBM-Proxy-Key`), and the app answers nobody without it.
- **Stopping and starting TAK Server:** a restore needs it, and the app asks through a file in its data folder. The console does it, with only four words allowed: stop, start, restart and status. A box on the Deploy card turns it off.
- **Start, Restart, Stop, Update, Check** and the container's log are on its page in the console. Update installs the newest published release from GitHub, never an older one. Check only looks.
- **Manual Update:** takes a release's Source code (tar.gz) file from GitHub. If the build fails, the code that was there is put back.
- **Remove:** stops and removes the container, its web address and its Authentik application. Its data (backups, history, audit log and settings) stays in `~/tdbm/data` of the console's user, and a new Deploy carries on with it.
- **Ports:** none opened. The app listens on `127.0.0.1:8098` only, and Caddy reaches it there.

## Files

| File | What it is |
|---|---|
| `modules/tdbm.py` | the module |
| `templates/tdbm.html` | its page in the console |
| `static/logos/tdbm-logo.png` | its logo |
| [`../../installer/infratak_hooks.py`](../../installer/infratak_hooks.py) | adds the lines infra-TAK's `app.py` needs, between marker lines, and takes them out again |
| [`../../installer/install-infratak-head.sh`](../../installer/install-infratak-head.sh) | the installer; `installer/build-infratak.sh` packs all of these into one file |

The lines in `app.py` don't depend on which other modules are there. An infra-TAK update takes them out, so the installer also puts `infratak_hooks.py` and a copy of the module in `/usr/local/lib/tdbm-infratak`, and a systemd drop-in runs it before each start of the console. It puts the lines back if they still fit: each place they go has to be there once, and every helper they use has to be there and be called the same way. If they don't fit, or the console fails to start three times with them on a new infra-TAK version, it leaves infra-TAK as it came, without the module. The app's own container keeps running. If infra-TAK gets this module itself one day, it does nothing.
