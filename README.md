# TDBM – TAK Database Manager

<p align="center"><img src="docs/logo.png" width="260" alt="TDBM shield"></p>

[![Buy Me a Coffee](https://img.shields.io/badge/Buy_me_a_coffee-support-FFDD00?logo=buymeacoffee&logoColor=black)](https://www.buymeacoffee.com/sect0101)

**A web page for TAK Server admins to back up, restore, clean up and fix the TAK Server database without breaking it.** It runs next to TAK Server in Docker, on an [infra-TAK](https://github.com/takwerx/infra-TAK) box (signing people in through Authentik) or on a plain TAK Server (with its own HTTPS port and admin accounts). Nothing changes until you turn on Maintenance Mode, every change is previewed first, and everything it removes can be put back.

> [!CAUTION]
> **For experienced TAK Server admins.** TDBM works directly on TAK Server's database. It is built to be careful: read-only until Maintenance Mode is on, every change previewed, undo, and backups that can be test-restored. Even so, a wrong cleanup, restore or SQL change can remove data that your users and devices depend on. Use it only if you know how your TAK Server, its database and its users fit together. Make a backup first, and try changes on a test server before your live one.

> Current version: 1.0.6

<p align="center"><img src="docs/screenshots/dashboard.png" width="900" alt="TDBM Dashboard"></p>

## Features

- **Dashboard:** database size, TAK Server up or down, last backup, CoT history, devices, Data Syncs, data packages, disk space and a "needs attention" list with a button to the fix
- **Backups:** back up now or on a schedule, with a test restore of each backup, retention rules, download and upload, restore and roll back
- **Cleanup:** old CoT (keeping the newest report from each device if you like), GeoChat, connection history, devices not seen, expired, old and duplicate data packages, ATAK error logs, expired enrollment certificates, stale Data Sync subscriptions and inactive Data Syncs
- **Users & Groups:** users from Authentik or TAK Server's UserAuthenticationFile.xml with their devices and last seen; disable, delete or change groups; scan which groups are in use; rename or merge groups without losing data; remove unused groups
- **Data Sync and Data Packages:** Data Sync subscribers, files and items; change owner and expiration; export a Data Sync as a data package; download, expire or delete data packages
- **CoT:** CoT per month and type, the busiest devices, and track export as KML or CSV
- **Maintenance and Fix-It:** restart TAK Server, see and stop long queries, VACUUM and REINDEX; health checks with fixes, and "why can't this user see this Data Sync?"
- **SQL:** a read-only console with ready-made queries, plus an expert mode for UPDATE and DELETE that must be committed by hand
- **History & Undo, Audit Log:** every change can be put back, and every action is logged (CSV download)
- **Day, Night and device themes**, the same as [TAK Data Connection Package Creator Web](https://github.com/SECT0101/TAKDataConnectionPackageCreatorWeb)

## How it keeps the database safe

- **Read-only until you say so.** Looking around never changes anything. Changes need Maintenance Mode, which turns itself off after 30 minutes.
- **Preview first.** Every cleanup shows exactly what it would remove, with examples. Big ones (50 rows or more) need the number typed back, for example `DELETE 14212`.
- **Undo.** Every removed or changed row is copied first, in the same transaction, to the `tdbm_undo` schema. History & Undo puts it back (kept 14 days by default). User and group changes in Authentik or UserAuthenticationFile.xml can be undone too.
- **Restores never overwrite.** The backup goes into a new database and is checked, a safety backup of the live database is made, and then the two are swapped by renaming. The old database is kept, so **Roll back** swaps it back.
- **Protected.** TAK Server's own Data Syncs (`exchecktemplates`, `citrap`), `__ANON__`, your own account and infra-TAK's service accounts are never touched. Revoked certificates that have not expired are never removed.
- **Room checked first.** Before a test restore, a restore or a big undo copy, TDBM checks the free space on the database server's disk and stops if it would run short.
- **Big jobs run in the background.** Cleanups over 200,000 rows, their undo, group merges and group removals run as jobs with a live log, so a browser timeout never leaves a half-done change.

## Screenshots

| | |
|---|---|
| <img src="docs/screenshots/backups.png" width="440" alt="Backups"> | <img src="docs/screenshots/cleanup-night.png" width="440" alt="Cleanup, night theme"> |
| Backups | Cleanup (night theme) |
| <img src="docs/screenshots/users-and-groups.png" width="440" alt="Users and groups"> | <img src="docs/screenshots/history-and-undo.png" width="440" alt="History and undo"> |
| Users & Groups | History & Undo |

All screenshots use demo data.

## Requirements

| | |
|---|---|
| Server | Linux with TAK Server 5.x in `/opt/tak` (amd64 or arm64), installed by infra-TAK or by hand |
| Docker | Docker Engine with the Compose plugin |
| Database | TAK Server's PostgreSQL 13 to 18 (`cot`), found automatically from CoreConfig.xml |
| Sign-in | Authentik (`authentik Admins`) on infra-TAK, or TDBM's own admin accounts |

## Quick start

1. Download `TDBM-1.0.6.zip` from the latest release (the installer and `README.TXT`) and copy it to the TAK Server.
2. Unzip it and run the installer:
   ```
   unzip -o TDBM-1.0.6.zip
   sudo bash install-tdbm-1.0.6.sh
   ```
3. Press Enter to accept the defaults. On infra-TAK the page is `https://db.<your domain>` behind Authentik; on a plain TAK Server the installer prints the HTTPS address and creates the first admin account.
4. Open the page, check the **Dashboard**, and make your first backup on **Backups**.

At the end the installer checks that the running TDBM is the build it just installed and stops with an error if the old one is still answering.

To remove TDBM: `sudo bash install-tdbm-1.0.6.sh --uninstall` (keeps backups and history; add `--purge` to remove them too).

## infra-TAK Marketplace edition

This is a separate edition for infra-TAK, tried on 10.5.1-alpha and 10.5.2-alpha. TDBM gets a card in infra-TAK's Marketplace and a page in its console, with Deploy, Start, Restart, Stop, Update and Remove. The page is at `https://db.<your domain>`, and Authentik is the only sign-in.

1. Download `TDBM-1.0.6-infra-TAK.zip` from the latest release and copy it to the infra-TAK server.
2. Unzip it and run the installer. It checks the server, shows what it will do and asks once:
   ```
   unzip -o TDBM-1.0.6-infra-TAK.zip
   sudo bash install-tdbm-infratak-1.0.6.sh
   ```
3. In infra-TAK, open **Marketplace**, then **TAK Database Manager**, and press **Deploy**.

If TDBM is already on the server from the installer above, this one copies its data over and puts the old install aside, with nothing deleted. infra-TAK's own updates don't take it out: a small script puts it back before the console starts. If an update changes infra-TAK in a way it no longer fits, infra-TAK runs without it, and the installer from a newer release brings it back. More is in [deploy/infra-tak](deploy/infra-tak/README.md).

## What the installer changes

- `/opt/tdbm/`: the app, backups, history and settings. The database server's data folder is mounted read-only, only to measure free space
- `/etc/caddy/snippets.d/61-tdbm.caddy` and an Authentik application "TDBM" for `authentik Admins` (infra-TAK only)
- Only if you answer yes: a small host helper (`tdbm-takctl.path`) that lets TDBM stop, start and restart TAK Server and nothing else

## Security notes

- **Sign-in:** with Authentik, Authentik signs people in before they reach TDBM, and only *authentik Admins* get through. Caddy removes any sign-in headers a browser sends.
- **No way around Caddy:** on infra-TAK the app listens only on `127.0.0.1` and answers only requests carrying a random secret that Caddy adds. Other programs and containers on the server cannot reach it with a made-up user.
- **Own admin accounts (no Authentik):** TDBM serves HTTPS on its own port. Passwords are stored as scrypt hashes, a sign-in lasts 12 hours, and five wrong passwords lock that name or address for 15 minutes.
- **Least access:** the container is read-only with all Linux capabilities dropped except reading TAK Server's files. It reads CoreConfig.xml (for the database) and TAK Server's certificates, and writes only to its own data folder and, on a plain TAK Server, `UserAuthenticationFile.xml` (a copy is kept before each change).
- **Secrets:** `/opt/tdbm/tdbm.env` (mode 600) holds the TAK Server certificate password and, on infra-TAK, the Authentik API token. The database password is read from CoreConfig.xml and is never stored by TDBM.
- **SQL console:** read-only by default. Expert mode refuses DROP, ALTER, TRUNCATE, changes outside TAK Server's own tables, and UPDATE or DELETE without WHERE.
- **Backups:** a backup holds the whole database and a copy of CoreConfig.xml with its passwords. Uploaded backups are checked before they can be restored.
- **TAK Server control:** the optional `tdbm-takctl` helper on the host can only stop, start and restart TAK Server.

## Repository layout

```
installer/
├── install-head.sh    # the installer (Docker, Caddy, Authentik, TAK Server helper)
├── build.sh           # packs the app into dist/install-tdbm-<version>.sh
├── install-infratak-head.sh, infratak_hooks.py   # the infra-TAK Marketplace edition's installer
└── build-infratak.sh  # packs that one
deploy/infra-tak/      # the infra-TAK Marketplace edition: module, page and logo
tdbm/                  # the app (Python, Flask)
├── web.py             # pages and API
├── db.py, backups.py  # database access, undo copies; backup, test restore, restore
├── cleanup.py         # cleanup tasks and group changes
├── inventory.py       # dashboard, users, Data Syncs, data packages, CoT
├── maint.py           # maintenance, Fix-It checks, SQL console
├── directory.py       # Authentik and UserAuthenticationFile.xml
├── tak.py             # TAK Server: admin API, restart helper, retention policy
├── auth.py, access.py # sign-in: own admin accounts, Authentik
├── jobs.py, store.py  # background jobs; settings, history and audit log
└── static/            # web page, styles, logo and font
Dockerfile, docker-compose.yml, requirements.txt
docs/
├── README.TXT         # the user guide (also in the release zip)
├── README-infra-TAK.TXT    # the same for the infra-TAK Marketplace edition
├── licenses/          # DejaVu font license
├── screenshots/       # demo-data screenshots
├── logo.png           # the TDBM logo
└── social-preview.png # link preview image
.github/
└── FUNDING.yml        # Buy Me a Coffee (Sponsor button)
```

## Building from source

The app is Python (Flask) in a Docker image. To build the installer with the app packed in:

```
bash installer/build.sh
```

This writes `dist/install-tdbm-<version>.sh`. `bash installer/build-infratak.sh` does the same for the infra-TAK Marketplace edition.

## Credits

- [DejaVu Sans Mono](https://dejavu-fonts.github.io/) font (Bitstream Vera license), see `docs/licenses/`
- Database tools: PostgreSQL client tools from the PostgreSQL project, and [psycopg](https://www.psycopg.org/) (LGPL)

## Legal

Use TDBM only on TAK Servers you administer or are authorized to manage. A downloaded backup holds the whole database and CoreConfig.xml with its passwords: keep it as safe as the server. You are responsible for complying with all applicable laws and policies. This project is not affiliated with or endorsed by the TAK Product Center or the infra-TAK project.

## License

GNU AGPL-3.0-or-later, see [LICENSE](LICENSE). Copyright (c) 2026 SECT0101.
