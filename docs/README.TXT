TDBM - TAK Database Manager 1.0.2
=================================

A web page for TAK Server admins to back up, restore, clean up and fix the
TAK Server database (PostgreSQL "cot") without breaking it. It runs next to
TAK Server in Docker: behind Caddy and Authentik on an infra-TAK server, or
with its own HTTPS port and admin accounts on a plain TAK Server.

WARNING: FOR EXPERIENCED TAK SERVER ADMINS
TDBM works directly on TAK Server's database. It is built to be careful
(read-only until Maintenance Mode is on, every change previewed, undo,
backups that can be test-restored), but a wrong cleanup, restore or SQL
change can still remove data that your users and devices depend on. Use it
only if you know how your TAK Server, its database and its users fit
together. Make a backup first, and try changes on a test server before your
live one.

NEEDS
  - Linux with TAK Server 5.x in /opt/tak (infra-TAK or installed by hand)
  - Docker Engine with the Compose plugin
  - Sign-in: Authentik ("authentik Admins") on infra-TAK, or TDBM's own
    admin accounts

INSTALL
1. Copy TDBM-1.0.2.zip to the TAK Server and unzip it:
     unzip -o TDBM-1.0.2.zip
2. Run the installer and press Enter to accept the defaults:
     sudo bash install-tdbm-1.0.2.sh
3. On infra-TAK the page is https://db.<your domain> behind Authentik.
   On a plain TAK Server the installer creates the first admin account and
   prints the HTTPS address (https://<server name or IP>:<port>).
4. Open the page, check the Dashboard and make your first backup on the
   Backups tab.

At the end the installer checks that the running TDBM is the build it just
installed, and stops with an error if the old one is still answering.

UPDATE
Run the new installer the same way. Backups, history and settings are kept.

REMOVE
  sudo bash install-tdbm-1.0.2.sh --uninstall
  (keeps backups and history; add --purge to remove them too)

HOW IT KEEPS THE DATABASE SAFE
  - Read-only until you turn on Maintenance Mode (it turns itself off after
    30 minutes).
  - Every cleanup shows what it would remove first. 50 rows or more need the
    number typed back, for example DELETE 14212.
  - Every removed or changed row is copied first, so History & Undo can put
    it back (kept 14 days by default).
  - A restore goes into a new database and is swapped in by renaming. The
    old database is kept, so Roll back swaps it back.
  - TAK Server's own Data Syncs, __ANON__, your own account and infra-TAK's
    service accounts are never touched.
  - Free disk space is checked before test restores, restores and big undo
    copies.
  - Big jobs run in the background with a live log.

TABS
  Dashboard        size, TAK Server status, last backup, warnings
  Backups          back up, schedule, test restore, download, upload,
                   restore, roll back
  Cleanup          old CoT, GeoChat, connection history, old devices, data
                   packages, ATAK logs, expired certificates, stale
                   Data Sync subscriptions, inactive Data Syncs
  Users & Groups   users, devices, groups: change, rename, merge, remove
  Data Sync        subscribers, files, owner, expiration, export, delete
  Data Packages    download, expire, delete
  CoT              CoT per month and type, busiest devices, KML/CSV export
  Maintenance      restart TAK Server, long queries, VACUUM, REINDEX
  Fix-It           health checks with fixes
  SQL              read-only console; expert mode with commit or roll back
  History & Undo, Audit Log, Settings

WHAT THE INSTALLER CHANGES
  /opt/tdbm/       the app, backups, history and settings
  Caddy            /etc/caddy/snippets.d/61-tdbm.caddy (infra-TAK only)
  Authentik        an application "TDBM" for authentik Admins (infra-TAK)
  tdbm-takctl      only if you answer yes: lets TDBM stop, start and
                   restart TAK Server, nothing else

LEGAL
Use TDBM only on TAK Servers you administer or are authorized to manage.
A downloaded backup holds the whole database and CoreConfig.xml with its
passwords: keep it as safe as the server. You are responsible for complying
with all applicable laws and policies. Not affiliated with or endorsed by the
TAK Product Center or the infra-TAK project.

License: GNU AGPL-3.0-or-later. Copyright (c) 2026 SECT0101.
Source: github.com/SECT0101/TAKDatabaseManager
