# Changelog

TDBM versions. Newest first.

## 1.0.7
The app works as before. For the infra-TAK Marketplace edition, run the new installer once: the Update button doesn't bring these fixes.

- Security, infra-TAK Marketplace edition: if infra-TAK couldn't limit TDBM to Authentik admins while it was being deployed, Deploy still finished, and any Authentik user could have opened the page until the console next started. Deploy now stops instead.
- Security, both editions: someone who had already broken into TDBM's container could make the server delete a file named "request", or write one named "result", in another folder. The part that stops and starts TAK Server now works only in TDBM's own folder.

## 1.0.6
The app works as before. For the infra-TAK Marketplace edition, run the new installer once.

- infra-TAK Marketplace edition: an infra-TAK update no longer takes TDBM out of the Marketplace. A small script puts it back before infra-TAK's console starts. If the new infra-TAK is too different, infra-TAK runs without it instead of failing.
- infra-TAK Marketplace edition: the installer works on any infra-TAK version it fits, not only 10.5.1-alpha. It checks first, and changes nothing if it doesn't fit.
- Security: the Python packages are now checked against their known hashes when the container is built.

## 1.0.5
Update recommended for every server where backups are uploaded.

- Security: a specially made backup file could still hide a command from the check of uploaded backups, and it ran when the backup was restored. It took a signed-in admin to upload and restore such a file. The check now reads a backup the way PostgreSQL does, and refuses anything that could be read two ways. Backups made by TDBM or pg_dump still pass. Only upload backups you trust: code inside a database function can't be fully checked.

## 1.0.4
Update recommended for every server.

- Security: Expert mode in the SQL tab could still be made to change PostgreSQL's own tables, and a few server functions (such as resetting statistics) ran in read-only mode. It took an admin who was already signed in. PostgreSQL itself now says which tables a change touches before it runs, and only TAK Server's tables are allowed.
- Security: the check of uploaded backups now accepts only the kinds of statement a real backup contains. Before, it looked for known bad ones, and a specially made file could get past it. Only upload backups you trust: code inside a database function can't be fully checked.
- Security: requests sent very slowly can't block the page behind Caddy either. 1.0.3 fixed this only for TDBM's own HTTPS port.
- Security, own admin accounts: sign-in tries from someone who is locked out no longer slow the page down or fill the audit log.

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
