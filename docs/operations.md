# Running DocWiki

All commands run in the container, as root.

## Checking

```bash
docwiki doctor
```

```bash
journalctl -u docwiki-web -u docwiki-worker -u caddy -f
```

## Upgrading to a new release

Take a Proxmox snapshot or backup of the container first. Then, with `<tag>`
the new release:

```bash
cd /root && wget https://github.com/mastifdogo/DMS/releases/download/<tag>/docwiki-<tag>-linux-amd64.tar.gz
```

Check it against `SHA256SUMS` on the release page:

```bash
sha256sum docwiki-<tag>-linux-amd64.tar.gz
```

```bash
tar -xzf docwiki-<tag>-linux-amd64.tar.gz
```

```bash
INSTALL_PACKAGES=1 sh docwiki-<tag>/deploy/install.sh
```

The installer upgrades the app, installs any Debian package the new release
needs, applies database changes and restarts the services. Your documents,
login, tokens and settings stay.

**Upgrading from 0.1 (plain HTTP) to 0.2 or later** also sets up HTTPS: the
installer prints the new `https://` address and the root certificate's
fingerprint. From then on `http://…:8080` no longer answers. Every device
must trust the root ([https.md](https.md)), and every API client, the wiki
included, must change its address to `https://<name>` and be given the root
([api.md](api.md)). The step is safe to repeat: `docwiki upgrade-tls`.

## Backups

- **Database:** `docwiki-backup.timer` writes a consistent copy to
  `/data/backups` every night and keeps 14. By hand: `docwiki backup`.
- **Documents:** originals and searchable PDFs are on the NAS already; back
  up the NAS.
- **Not backed up, on purpose:** the HTTPS certificate authority's key. A
  rebuilt container gets a new one; see [https.md](https.md).
- `/etc/docwiki/docwiki.env` holds the Claude API key. Keep a copy of the
  key somewhere safe, not on the share.

## Restoring into a new container

1. Create the container as in [install-proxmox.md](install-proxmox.md), with
   the same NAS folder as `/data`, and let first boot finish.
2. Stop the services, put the newest backup in place, start them:

```bash
systemctl stop docwiki-web docwiki-worker
```

```bash
install -o docwiki -g docwiki -m 0640 "$(ls -t /data/backups/docwiki-*.db | head -n1)" /var/lib/docwiki/docwiki.db
```

```bash
rm -f /var/lib/docwiki/docwiki.db-wal /var/lib/docwiki/docwiki.db-shm
```

```bash
systemctl start docwiki-web docwiki-worker
```

The login and API tokens are in the database, so the old ones work again
(and the ones first boot made for the new container are gone). The HTTPS root
is new: trust it on each device and in each API client.

## Logins and tokens

```bash
docwiki create-admin
```

resets the password (prints a new one, to be changed at the next login).

```bash
docwiki api-token list
```

```bash
docwiki api-token create NAME
```

```bash
docwiki api-token revoke NAME
```
