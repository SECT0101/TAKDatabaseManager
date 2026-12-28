# Changelog

TDBM versions. Newest first.

## 1.0.3 infra-TAK Marketplace edition
An additional edition, with the same app: TDBM in infra-TAK's Marketplace, with Deploy, Update and Remove in the infra-TAK console and Authentik as the only sign-in. Made for infra-TAK 10.5.1-alpha.

## 1.0.3
Update recommended for every server.

- Backups, restores and test restores work with PostgreSQL 18, which TAK Server 5.8 uses. TDBM 1.0.2 refused them.
- Security: the SQL tab could be tricked into changing the database, reading files on the database server or running programs there, even in read-only mode. It took an admin who was already signed in. PostgreSQL now gets one statement at a time, and the ways around the checks are closed.
- Security: an uploaded backup is checked more strictly. A specially made file could hide commands from the check that ran when it was restored. Only upload backups you trust.
- Security, own admin accounts: nobody can fill the server's memory through the sign-in page any more, or lock an admin out by guessing passwords from another address.
- Security, own HTTPS port: a few very slow connections can't block the page for everyone any more.
- Security, own admin accounts: signing out, changing a password or removing an admin ends those sessions at once. Restarting TDBM signs everyone out.
- Security: the TAK Server stop/start helper never writes through a link left in its folder, and text from TAK devices can't run as a formula when an exported .csv file is opened in a spreadsheet.

## 1.0.2
First release. (1.0.0 and 1.0.1 were test builds that were never published.)

- Dashboard, Backups, Cleanup, Users & Groups, Data Sync, Data Packages, CoT, Maintenance, Fix-It, SQL, History & Undo, Audit Log and Settings
- Read-only until Maintenance Mode is on; every change is previewed, confirmed and can be undone
- Restores go into a new database and are swapped in by renaming, so they can be rolled back
- Free space on the database server is checked before test restores, restores and big undo copies
- Big cleanups, their undo, group merges and group removals run as background jobs
- Works on infra-TAK (Caddy and Authentik) and on a plain TAK Server (own HTTPS port and admin accounts)
- Day, Night and device themes, the same as TAK Data Connection Package Creator Web
- One installer file: installs, updates (keeps backups, history and settings) and uninstalls; it checks that the running TDBM is the build it just installed
