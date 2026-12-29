TAK Database Manager (TDBM) 1.0.7
infra-TAK Marketplace edition
=================================

A web page that backs up, restores, cleans up and fixes the TAK Server
database.

This edition is deployed and updated from infra-TAK's Marketplace, and signs
people in with Authentik only.

WARNING: FOR EXPERIENCED TAK SERVER ADMINS
TDBM works directly on TAK Server's database. Make a backup first, and try
changes on a test server before your live one.

NEEDS
  - infra-TAK with TAK Server, Caddy and Authentik on this server (tried on
    infra-TAK 10.5.1-alpha and 10.5.2-alpha)
  - A DNS name for the page, for example db.example.com, pointing to
    the server

INSTALL
1. Copy TDBM-1.0.7-infra-TAK.zip to the infra-TAK server and unzip it:
     unzip -o TDBM-1.0.7-infra-TAK.zip
2. Run the installer. It checks the server, shows what it will do and asks
   once:
     sudo bash install-tdbm-infratak-1.0.7.sh
3. In infra-TAK, open Marketplace, then TAK Database Manager,
   and press Deploy. The build takes a few minutes.
4. Open the page, check the Dashboard and make your first backup on the
   Backups tab.

IF TDBM IS ALREADY ON THE SERVER
The installer finds an install made by TDBM's own installer, copies
its data over and renames its folder. Nothing is deleted. Its page is off from
then until you press Deploy.

UPDATE
Press Update on its page in infra-TAK.
After an infra-TAK update it comes back by itself. If the new infra-TAK is too
different, infra-TAK runs without it: run the installer from a newer release.

REMOVE
Press Remove on its page in infra-TAK, then:
  sudo bash install-tdbm-infratak-1.0.7.sh --uninstall
Its data stays on the server.

LEGAL
Use TDBM only on TAK Servers you administer or are authorized to
manage. You are responsible for complying with all applicable laws and
policies. Not affiliated with or endorsed by the TAK Product Center or the
infra-TAK project.

License: GNU AGPL-3.0-or-later. Copyright (c) 2026 SECT0101.
Source: github.com/SECT0101/TAKDatabaseManager
