# Installing DMS on Proxmox

Commands marked **host** run in the Proxmox node's shell (Datacenter → the
node → Shell). Commands marked **container** run inside the DMS container
(`pct enter <ctid>` on the host, or the container's Console). `<ctid>` is the
container's number, `<nas-ip>` and `<path>` are your NAS's address and export.

The layout: the NAS share is mounted **on the Proxmox host**, and one folder
of it is handed to the container as `/data`. The container never mounts NFS
itself and has no NFS client. The database stays on the container's own disk.

## 1. The NAS export

On the NAS, export a share over **NFSv4.2**, allowed for the Proxmox host's IP
address only. Files must end up writable by the container's service user,
which the host sees as UID and GID **100990**. Choose one:

- **Map all users** (Synology: "Map all users to admin"; TrueNAS: Mapall
  user/group; plain Linux: `all_squash,anonuid=…,anongid=…`). Every write
  becomes the NAS user that owns the folder. Simplest; nothing to chown.
- **Or** leave IDs unmapped and `chown` the folder to 100990 from the host
  (step 3).

## 2. Mount it on the Proxmox host

**host**, as Proxmox storage:

```bash
pvesm add nfs nas --server <nas-ip> --export <path> --path /mnt/pve/nas --content images --options vers=4.2
```

Or, instead, a line in `/etc/fstab` (then `mkdir -p /mnt/pve/nas && mount /mnt/pve/nas`):

```
<nas-ip>:<path> /mnt/pve/nas nfs4 vers=4.2,hard,_netdev 0 0
```

A **hard** mount is what you want (the default; never `soft`): when the NAS
is away, programs wait instead of getting half-written files.

Check what was really negotiated, **host**:

```bash
nfsstat -m
```

Look for `vers=4.2` and `hard` on the `/mnt/pve/nas` line.

## 3. The folder for DMS

**host**:

```bash
mkdir -p /mnt/pve/nas/dms
```

If you did not choose "map all users" on the NAS:

```bash
chown -R 100990:100990 /mnt/pve/nas/dms
```

If files then show as owned by `nobody` although the owner is right on the
NAS, that is NFSv4 name mapping: set the same `Domain = …` in
`/etc/idmapd.conf` on the host and on the NAS, and remount.

## 4. Download the template

**host**. The template always has the same name and address; it is not
rebuilt for every release, because a new container installs the newest
DMS release itself at first boot.

With the repository private, the template has no public link: the
download needs a GitHub token. Make one at
<https://github.com/settings/personal-access-tokens/new>: a **fine-grained**
token, *Only select repositories* → `mastifdogo/DMS`, *Repository permissions* →
**Contents: Read-only**, nothing else. The same token goes into the
container afterwards, so it can update itself. Keep it somewhere safe
(GitHub shows it once).

```bash
read -rs GITHUB_TOKEN && export GITHUB_TOKEN     # paste the token, then Enter
curl -fsSL -H "Authorization: Bearer $GITHUB_TOKEN" -H "Accept: application/vnd.github.raw" \
  -o pve-template.sh https://api.github.com/repos/mastifdogo/DMS/contents/deploy/pve-template.sh
sh pve-template.sh download
```

It saves `/var/lib/vz/template/cache/debian-13-dms_amd64.tar.zst` after
checking it against the release's `SHA256SUMS`. (While the repository is
still public, `wget` of
`https://github.com/mastifdogo/DMS/releases/download/lxc-template/debian-13-dms_amd64.tar.zst`
works too.)

## 5. Create the container

**host**. Unprivileged, **nesting on** (the services will not start without
it), 2 cores, 2 GB RAM, 16 GB disk. The hostname becomes part of the HTTPS
certificate: with `--hostname dms` the address will be `https://dms.lan/`.

```bash
pct create <ctid> local:vztmpl/debian-13-dms_amd64.tar.zst --hostname dms --unprivileged 1 --features nesting=1 --cores 2 --memory 2048 --swap 512 --rootfs local-lvm:16 --net0 name=eth0,bridge=vmbr0,ip=dhcp --password
```

The password asked for is root's, for the console. The template has none.
A fixed address (`ip=192.168.1.50/24,gw=192.168.1.1`) or a DHCP reservation
on your router is better than a changing one: the address is in the
certificate, and other programs are configured with it.

Before its first start, give the container the token, so first boot can
install the newest release from the private repository (in the same shell,
or with `GITHUB_TOKEN` set again):

```bash
sh pve-template.sh token <ctid>
```

It writes `/etc/dms/github-token` inside the container (root-only). Without
it the container still starts, and its **Updates** page says to save a
token there. A token can be saved, replaced or removed on that page at any
time.

## 6. Give it the NAS folder, before the first start

**host**:

```bash
pct set <ctid> -mp0 /mnt/pve/nas/dms,mp=/data
```

```bash
pct start <ctid>
```

First boot takes under a minute. It creates this container's own SSH keys,
login, API token, database and HTTPS certificate authority.

## 7. First look

**host**:

```bash
pct exec <ctid> -- systemctl status dms-firstboot dms-web dms-worker caddy --no-pager
```

```bash
pct exec <ctid> -- dms doctor
```

```bash
pct exec <ctid> -- cat /etc/motd
```

The last one shows the address, the **root certificate's fingerprint**, and
where the first password is (`/root/dms-admin-password`).

At first boot the container also asks GitHub for the newest DMS release
and installs it if the template is older, so DMS may restart once in the
first minutes. Later updates: the Updates page, see
[operations.md](operations.md#updates).

## 8. Trust the certificate, then log in

On your computer: download `http://dms.lan/ca.crt`, compare its fingerprint
with the one from step 7, install it. The steps for each system are in
[https.md](https.md). Then open `https://dms.lan/`: it must load without a
warning. Log in as `admin` with the password from the file; you are asked to
choose your own at once (4 characters or more). Afterwards, **container**:

```bash
rm /root/dms-admin-password
```

If `dms.lan` does not resolve on your network, use the IP address
(`https://192.168.1.50/`, also in the certificate), or add the name your
router does give it: `dms tls add-name <name>`.

## 9. The Claude API key (optional)

Without a key DMS runs with Tesseract only: search works; summaries,
handwriting and Ask do not. **container**:

Signed in to DMS, open **Settings → Claude**, paste the key and choose **Save
key**. DMS checks it with Anthropic, keeps it in one file on the container's
disk (not in the database, its backups or on the NAS) and never shows it
again. Waiting documents continue within a minute; no restart is needed.

The key can also be put after `ANTHROPIC_API_KEY=` in `/etc/dms/dms.env`; a
key saved in Settings is used instead of that one.

The key is never written to a log. A monthly spend cap
(`DMS_MONTHLY_SPEND_CAP_USD`, default 10) is in the same file.

## Backups to the NAS

Until DMS has somewhere to back up to there are no backups, and updates
install nothing (Settings and Status say "not set up").

**The way to do it now:** pass a folder on the NAS into the container at
`/backup` from the Proxmox host, and DMS writes its backups there:

```sh
sh pve-template.sh backup <ctid> /mnt/pve/nas/dms
pct reboot <ctid>
```

Step by step, from the NAS's share to a restore:
[backup-folder.md](backup-folder.md).

**The older way, still there:** an NFS export set on the web page. Give the
backups a dataset of their own on the NAS, then open
**Settings → Backups**, fill in the server, export path and folder, press
**Test**, then **Save**. DMS connects to it itself over NFSv4.2: no mount on
the Proxmox host and no `chown` are needed for it. On the NAS, allow the
container's IP address, set a Mapall user, leave **Allow non-root mount**
off, and add periodic snapshots. [operations.md](operations.md#backups) has
the details.

## A Samba share for desktops (optional)

To browse the documents from Windows, Mac or Linux desktops, switch on
**Settings → Samba share** and choose a login and password. The documents
appear in a folder for each tag, read-only, and an Import folder takes in
whatever is dropped into it: point scanners' "scan to folder" and phones'
share targets there too. See [operations.md](operations.md#the-samba-share).

## 10. A test document

Copy a scan into the `consume` folder on the NAS
(`/mnt/pve/nas/dms/consume` on the host), or use Upload in the web page.
Within a minute or two it appears in Search with its text. The original is
moved to `originals/YYYY/MM`, a searchable PDF is written to `archive/`.

## Tailscale (optional)

An unprivileged container has no `/dev/net/tun`. **host**: add these two
lines to `/etc/pve/lxc/<ctid>.conf`, then `pct reboot <ctid>`:

```
lxc.cgroup2.devices.allow: c 10:200 rwm
lxc.mount.entry: /dev/net/tun dev/net/tun none bind,create=file
```

**container**: install Tailscale as its site describes for Debian, then:

```bash
systemctl enable --now tailscaled
```

```bash
tailscale up
```

```bash
dms tls add-name "$(tailscale ip -4)"
```

Devices on your tailnet then open `https://dms/` (MagicDNS short name) or
the `100.x` address. For the full `….ts.net` name see [https.md](https.md).

## The wiki and other programs

They use the API at `https://dms.lan/api/v1` with the token in
`/root/dms-api-token` and the root certificate: [api.md](api.md).

## When something is wrong

| What you see | Do this |
|---|---|
| Console returns to `login:` at once | **host**: `pct enter <ctid>` always works; then `passwd`. |
| A service failed with `226/NAMESPACE` | Nesting is off. **host**: `pct set <ctid> --features nesting=1`, `pct reboot <ctid>`. |
| "NAS unavailable" in the web page | **container**: `dms doctor` says whether `/data` is missing, not mounted or not writable, with the host command to fix it. Nothing is stored anywhere else meanwhile. |
| Browser certificate warning | The root is not installed on that device, or the name is not in the certificate: [https.md](https.md). |
| Caddy: `bind: permission denied` | [https.md](https.md), last section. |
| Forgot the `admin` password | **host**: `pct exec <ctid> -- dms reset-admin-password` prints a new one; the next sign-in asks you to choose your own. |
| First boot did not finish | **host**: `pct exec <ctid> -- journalctl -u dms-firstboot`. It runs again at the next start until it completes. |
