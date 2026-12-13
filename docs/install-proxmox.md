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

```bash
wget -O /var/lib/vz/template/cache/debian-13-dms_amd64.tar.zst https://github.com/mastifdogo/DMS/releases/download/lxc-template/debian-13-dms_amd64.tar.zst
```

Check it against the checksum on
<https://github.com/mastifdogo/DMS/releases/tag/lxc-template>:

```bash
sha256sum /var/lib/vz/template/cache/debian-13-dms_amd64.tar.zst
```

Or in the Proxmox GUI: local → CT Templates → **Download from URL**, with
that address and the SHA-256 checksum from the same page.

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

## Backups to an NFS export

Backups go only to an NFS export, set on the web page: until one is set
there are none, and updates install nothing (Settings and Status say "not
set up"). Give the backups a dataset of their own on the NAS, then open
**Settings → Backups**, fill in the server, export path and folder, press
**Test**, then **Save**. DMS connects to it itself over NFSv4.2: no mount on
the Proxmox host and no `chown` are needed for it. On the NAS, allow the
container's IP address, set a Mapall user, leave **Allow non-root mount**
off, and add periodic snapshots. [operations.md](operations.md#backups) has
the details.

## An ingest share for scanners and phones (optional)

To have scanners and phones save straight into DMS, give them an NFS export
(a dataset of their own, shared with this container's address and, if your
devices need it, over SMB as well) and enter it on **Settings → Ingest
share**: tick **Take in documents from this share**, choose how often to
check, press **Test**, then **Save**. DMS takes in each new file and deletes
it from the share; see [operations.md](operations.md#the-ingest-share).

## A Samba share for desktops (optional)

To browse the documents from Windows, Mac or Linux desktops, switch on
**Settings → Samba share** and choose a login and password. The documents
appear in a folder for each tag, read-only, and an Import folder takes in
whatever is dropped into it. See [operations.md](operations.md#the-samba-share).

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
| Forgot the `admin` password | **host**: `pct exec <ctid> -- dms create-admin` prints a new one; the next sign-in asks you to choose your own. |
| First boot did not finish | **host**: `pct exec <ctid> -- journalctl -u dms-firstboot`. It runs again at the next start until it completes. |
