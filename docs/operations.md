# Running DMS

All commands run in the container, as root.

## Checking

```bash
dms doctor
```

```bash
journalctl -u dms-web -u dms-worker -u caddy -f
```

## Updates

DMS installs new releases from GitHub itself (since 0.2.1; a container older than 0.6.0 needs [one upgrade by hand](#upgrading-by-hand) first).

- **In the browser:** Updates (at the foot of the sidebar) → **Check now**. If there
  is a newer release it is installed at once; the page stops answering for
  about a minute while DMS restarts.
- **On the console:** `dms update` does the same and prints the result.
- **Automatically:** off by default. Turn it on with the button on the Status
  page or `dms update --auto on`; DMS then checks once a day, around
  3 at night.
- **A new container** asks for the newest release once, at first boot, so an
  old template does not stay old.

What an update does, in order: finds the newest published release of
`mastifdogo/DMS` (pre-releases are skipped); downloads it and checks it
against the release's `SHA256SUMS`; backs up the database (to the NFS export
chosen on Settings → Backups);
keeps a copy of the installed version; runs the release's installer; restarts
DMS; and checks that it answers. If the installer fails or DMS does
not answer within a minute, the copy is put back and the Updates page says so.

Things to know:

- The container must reach `github.com` (and `pypi.org` or Debian's servers
  when a release changes its Python or Debian packages).
- **No backup, no update.** Until an NFS export is set on Settings →
  Backups, or while it cannot be written, the update stops before changing
  anything, and the Updates page says which. `dms doctor` says what is
  wrong. The one exception is the update a new container asks for at first
  boot, when the database is minutes old and there is nothing to back up.
- Going back restores the program, not the database. A release that changes
  the database layout says so in its notes; for those, take a Proxmox
  snapshot first, which is the only complete way back. The backup the update
  made is on the NFS export either way.
- The app itself cannot choose what gets installed. It can only ask "check
  now" and switch "automatic" on or off; a separate root program,
  `/usr/local/sbin/dms-update`, does the rest, and takes the repository
  from `/etc/dms/update-repo`, which only root can change.
- **A private repository needs a token.** Save a fine-grained GitHub token
  with *Contents: Read-only* on `mastifdogo/DMS` only under Updates → **GitHub
  token**. The page hands it to the updater, which keeps it in
  `/etc/dms/github-token` (root, 0600; the app can't read it back), uses it
  only with GitHub's API, and checks for updates with it straight away.
  **Remove** forgets it. From the Proxmox host, `sh pve-template.sh token
  <ctid>` (install-proxmox.md, step 5) puts one into a container. When it
  expires, the Updates page says GitHub refused it: save a new one.

When it does not work:

```bash
journalctl -u dms-update --no-pager -n 50
```

```bash
systemctl status dms-update.path dms-update.timer --no-pager
```

```bash
cat /var/lib/dms/update-status/status.json
```

## Upgrading by hand

Needed once for a container on a release older than 0.6.0, and whenever the
container cannot reach GitHub. Releases before 0.6.0 used another name for the
app: their updater looks for download files that no longer exist, so it
reports that there is nothing new. The installer of 0.6.0 or later renames
everything on such a container in place (service user, settings, database,
certificate authority, backups on the NAS) and keeps your documents, login,
tokens and certificates. Afterwards the command is `dms`, the settings are in
`/etc/dms/dms.env`, and updates work from the Updates page again. Take a Proxmox snapshot or backup
of the container first. Then, with `<tag>` the new release:

```bash
cd /root && wget https://github.com/mastifdogo/DMS/releases/download/<tag>/dms-<tag>-linux-amd64.tar.gz
```

Check it against `SHA256SUMS` on the release page:

```bash
sha256sum dms-<tag>-linux-amd64.tar.gz
```

```bash
tar -xzf dms-<tag>-linux-amd64.tar.gz
```

```bash
INSTALL_PACKAGES=1 sh dms-<tag>/deploy/install.sh
```

If the container has no `wget`, download the file on the Proxmox host and
copy it in with `pct push <ctid> dms-<tag>-linux-amd64.tar.gz /root/dms-<tag>-linux-amd64.tar.gz`.

The installer upgrades the app, installs any Debian package the new release
needs, applies database changes and restarts the services. Your documents,
login, tokens and settings stay.

**Upgrading from 0.1 (plain HTTP) to 0.2 or later** also sets up HTTPS: the
installer prints the new `https://` address and the root certificate's
fingerprint. From then on `http://…:8080` no longer answers. Every device
must trust the root ([https.md](https.md)), and every API client, the wiki
included, must change its address to `https://<name>` and be given the root
([api.md](api.md)). The step is safe to repeat: `dms upgrade-tls`.

## Backups

- **Database:** `dms-backup.timer` writes a consistent copy every night to
  the NFS export set on **Settings → Backups**, and so does every update
  before it installs anything. By hand: **Back up now** on that page, or
  `systemctl start dms-backup`. It is the only place a backup goes: until
  one is set, there are no backups and updates install nothing (Settings and
  Status say "not set up"). Releases before 0.9 could also write to
  `/data/backups`; that choice is gone, and the files already there are left
  alone (delete them when you no longer need them).
  - DMS writes to the export itself over NFSv4.2 (TCP port 2049); nothing is
    mounted, so no host bind mount or `chown` is needed for it. Each backup
    is a folder, `dms-YYYY-MM-DD_HH-MM-SS+ZZZZ/dms.db`, removed after the
    days you choose. Fill in the server, export path, folder, user and group
    ids, press **Test**, then **Save**. On the NAS: NFSv4 on, the export
    limited to this container's address, a Mapall user that owns only that
    dataset, **Allow non-root mount** off (DMS connects from a reserved
    port), and periodic snapshots of the dataset. NFS has no password, so
    only the admin can change this.
  - When **Test** fails, its message says which step: "refused the
    connection" (NFS service off, or a firewall), "doesn't offer NFS 4.2"
    (turn on NFSv4), "no export" (path or allowed hosts), "not permitted"
    (allowed hosts, or the reserved port). **"permission denied"** means
    the connection worked but the ids DMS sends (990 unless you changed them)
    can't write to the folder: the message names the folder's owner, group
    and mode. Set the export's Mapall User and Group to that owner (TrueNAS:
    Shares → NFS → edit → Advanced Options), or put the owner's ids in the
    form. A dataset owned by root needs an ordinary owner first; don't map
    to root.
  - **Show backups** lists the newest; **Download** gives you one's database.
    On the console: `dms backup --list` and `dms backup --fetch <name>`.
- **Documents:** originals and searchable PDFs are on the NAS already; back
  up the NAS.
- **Each document's details and text:** a sidecar file next to its original,
  `originals/<year>/<month>/<file>.dms.json`, holding the title, date, tags,
  summary and the text of every page. The worker rewrites it within seconds
  of any change (never while the NAS is away, and never on the container's
  disk). It is plain JSON; it holds no logins, tokens or keys. Sidecars are
  what make the nightly backup enough: whatever happened after the last
  backup is read back from them. `dms doctor` says if any are waiting to
  be written; `dms sidecars write` writes them now.
- **Not backed up, on purpose:** the HTTPS certificate authority's key. A
  rebuilt container gets a new one; see [https.md](https.md).
- `/etc/dms/dms.env` holds the Claude API key. Keep a copy of the
  key somewhere safe, not on the share.

## The Samba share

Desktops on the network can browse every document as files and drop new
ones in: **Settings → Samba share**. Tick **Share the documents over Samba**,
choose a login name and a password (8 characters or more; it is for the
share only, not for the web page), then **Save**. Within a few seconds smbd
is running, and the card shows the addresses:

- Windows: `\\<container address>\Documents` (File Explorer's address bar, or
  **Map network drive**). Type the address: Debian 13 has no package that
  makes the container show up under **Network** by itself.
- Mac: Finder → **Go → Connect to Server** → `smb://<container address>/Documents`.
- Linux: `smb://<container address>/Documents` in the file manager.

**Documents** is read-only. It has a folder for each tag and a subfolder for
each subtag: the tag `finance/taxes` is the folder `Finance › Taxes`. Each
document is named by its date, correspondent and title, for example
`2025-03-14 Hydro One - Bill.pdf`. The searchable PDF is shown once there is
one, and the original until then. A document with several tags is in each of
their folders. One without tags is in `Untagged`. A change of tags or
details shows within a minute. The folders hold only links, kept by the
worker in `/var/lib/dms/smb-view` on the container's disk, so nothing is
copied and nothing extra goes on the NAS. Documents tagged `local_only` are
left out unless **Include documents tagged local_only** is ticked.
`dms smb folders` rebuilds the folders on the spot.

**Import** (on unless unticked) is the `consume` folder on the NAS. A file
saved there is taken in like an upload once it has stopped changing, and
then it leaves the folder. A folder named `local_only` inside it keeps its
documents away from Claude. Mac's `._` and `.DS_Store` files are refused.
While the NAS is unavailable, Import can't be opened, and nothing is written
to the container's disk in its place.

Tags and subtags: on a document's page, type tags separated by commas, and
write a subtag as a path from the general to the specific: `finance/taxes/2025`.
Search's Tag filter shows them as a tree, and choosing a tag also finds its
subtags' documents. Claude uses existing subtags when it tags a document.

How it is set up: the app cannot change Samba itself. Saving writes a
request that `dms-smb.service` (root, started by `dms-smb.path`) checks
again and applies: it writes `/etc/samba/smb.conf` (any earlier one is kept
as `smb.conf.before-dms`) and the login name map, hands the password to
Samba, which keeps only its hash, and starts or stops `smbd` (and `wsdd`, if you installed it yourself).
DMS never stores the password. NetBIOS (`nmbd`) stays off, and only SMB 2 and
newer is spoken. Samba leaves the permission check to the NAS (`vfs objects = fake_perms`),
so a NAS export that maps all users to one works as well as a folder
chowned to 100990. If something is wrong: `journalctl -u dms-smb -u smbd`, and
`testparm -s`. To change the password from the console:
`smbpasswd dms` (the Samba account is always `dms`; the login name you chose
is mapped to it).

## Sending photos to Immich

DMS can send the photos it takes in (JPEG, PNG, TIFF and HEIC originals;
never PDFs) to your Immich photo library as well: **Settings → Immich**.

1. In Immich, open Account Settings → API Keys and make a key with the
   `asset.upload` permission (and `user.read`, which the check below uses).
2. In DMS, enter Immich's address (e.g. `http://immich.lan:2283`, the same
   one its web page uses) and the key, tick **Send each new photo to
   Immich** if you want that, then **Save**. DMS checks the key with Immich
   and refuses one Immich refuses. **Test** makes the same check without
   saving anything.
3. **Send existing photos** queues every photo already in DMS that isn't in
   Immich yet, and tries failed ones again. The card shows how many are
   waiting, sent and failed.

The worker uploads them one at a time from the originals on the NAS. DMS
keeps its own copy; Immich gets one too. A photo Immich already has counts
as sent. Immich takes each photo's date from the photo itself. A key Immich
refuses stops that photo at once ("Failed" on the card); an unreachable
Immich or a server error is tried again, up to five times. The key is kept
like the Claude key: one file beside the database, never shown again, not in
the database, its backups or on the NAS.

Documents tagged `local_only` are sent too by default, since that tag is
about Claude and Immich is your own server. Untick **Send photos tagged
local_only too** to keep them out of Immich; a photo tagged `local_only`
while it waits in the queue is then dropped from it, not counted as failed.

An Immich served over https with a self-signed certificate needs **Check
Immich's certificate** unticked; Test says so when that is the problem.
DMS reaches Immich directly, never through a proxy set in the environment.

## Restoring into a new container

1. Create the container as in [install-proxmox.md](install-proxmox.md), with
   the same NAS folder as `/data`, and let first boot finish.
2. Stop the services, put the newest backup in place, start them:

```bash
systemctl stop dms-web dms-worker
```

   First enter the backup export on the new container's
   **Settings → Backups** and press **Save**, then:

```bash
dms backup --list
```

```bash
install -o dms -g dms -m 0640 "$(dms backup --fetch <name from the list>)" /var/lib/dms/dms.db
```

```bash
rm -f /var/lib/dms/dms.db-wal /var/lib/dms/dms.db-shm
```

```bash
systemctl start dms-web dms-worker
```

3. Bring it up to date from the sidecar files. This adds the documents that
   arrived after that backup and updates the ones edited since, without
   running OCR or calling Claude again:

```bash
dms sidecars restore --dry-run
```

```bash
dms sidecars restore
```

   With no backup at all, the same command on the new, empty database
   rebuilds every document from its sidecar; only logins, API tokens, past
   questions and the record of Claude spending are not in sidecars. Files it
   lists as having no sidecar arrived moments before the container was lost:
   copy them into `consume` to have them processed.

The login and API tokens are in the database, so the old ones work again
(and the ones first boot made for the new container are gone). The HTTPS root
is new: trust it on each device and in each API client.

## Logins and tokens

```bash
dms reset-admin-password
```

resets the password (prints a new one, to be changed at the next login).
From the Proxmox host, without signing in to the container:
`pct exec <ctid> -- dms reset-admin-password`.

API tokens, the certificate's names and the Claude API key can also be managed
under **Settings** in DMS. A name added there is applied by a root unit
(`dms-tls.path`) within seconds; the app itself cannot change Caddy.

```bash
dms api-token list
```

```bash
dms api-token create NAME
```

```bash
dms api-token revoke NAME
```
