# Changelog

TDBM versions. Newest first.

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
