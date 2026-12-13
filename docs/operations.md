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

## The ingest share

Scanners and phones can save straight into an NFS export that DMS empties:
**Settings → Ingest share**. It is separate from the backup export (it can
be on the same NAS; give it a dataset or folder of its own).

- Fill in the server, export path, folder (empty for the whole export), user
  and group ids, and how often to check (1 to 60 minutes), tick **Take in
  documents from this share**, press **Test** (it counts the documents
  waiting and checks DMS may write and delete there), then **Save**.
- The worker checks it at that interval. Every folder in it is searched, so
  the dated folders scanners make are found; the folders are left in place.
  A file is taken once its size and time are the same at two checks in a
  row, so one still being written waits. It is then taken in exactly as an
  upload is (same duplicate check, OCR and naming), and deleted from the
  share only once it is stored under `/data`. A duplicate of a document DMS
  already has is deleted from the share too.
- Taken: PDF, JPEG, PNG, TIFF and HEIC. Other types are left on the share
  and listed on **Status**. Names starting with a dot, and names ending in
  `.part`, `.tmp`, `.crdownload` or `~`, are left alone (files still being
  copied).
- A file that fails is left and tried again at the next check; after three
  failures it is moved to `failed/` on the share with a `<name>.error.txt`
  beside it saying why, and listed on **Status**. Put it back in the share
  to try again. `failed/` itself is never read.
- A folder named `local_only` anywhere in the path keeps its documents away
  from Claude, as in the consume folder.
- **Status** shows the last check, what is waiting and what failed;
  `dms doctor` shows the last check too. NFS has no password, so only the
  admin can change these settings. On the NAS: NFSv4 on, the export limited
  to this container's address, and a Mapall user that owns the dataset, so
  DMS can delete what it has taken.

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
newer is spoken. If something is wrong: `journalctl -u dms-smb -u smbd`, and
`testparm -s`. To change the password from the console:
`smbpasswd dms` (the Samba account is always `dms`; the login name you chose
is mapped to it).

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
dms create-admin
```

resets the password (prints a new one, to be changed at the next login).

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
