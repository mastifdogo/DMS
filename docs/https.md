# HTTPS and DMS's certificate authority

DMS is reached only over HTTPS. Inside the container, Caddy listens on
ports 80 and 443 and passes requests to the app, which listens on
`127.0.0.1:8080` and nowhere else. There is no setting that brings plain HTTP
back.

The certificate is signed by a certificate authority (CA) that Caddy creates
**in your container, at its first boot**. No two containers share one, and
the template contains none. Nothing outside your network is involved.

The price is one step per device: each device (and each program, such as the
wiki) that opens DMS must be told once to trust this CA's root
certificate. Until then it shows a certificate warning.

> **This root can sign a certificate for any name**, not only DMS's. A
> device that trusts it would accept a fake `yourbank.com` from whoever holds
> the root's key. The key lives in the container
> (`/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.key`).
> Protect the container the way you would a password manager: no extra
> software in it, no access for others, and remove the root from a device
> again when you stop using DMS.

## 1. Read the fingerprint from the console

The fingerprint is the root's identity. Take it from a place only you can
reach: the container's console in Proxmox. It is shown above the login
prompt, in the login message, and by:

```bash
dms doctor
```

It looks like `3B:9F:…:A1` (32 pairs). The same value is on DMS's Status
page and in `GET /api/v1/status` (`tls.root_sha256`), but those are only
proof once the connection is already trusted.

## 2. Download the root

On the device, open (plain http, on purpose: nothing is trusted yet):

```
http://<dms-name>/ca.crt
```

This is the only thing DMS serves without HTTPS; every other http
address redirects. The file is public. It is a certificate, not a key.

## 3. Compare, then install

Check the downloaded file's SHA-256 fingerprint against the console **before**
trusting it. A file fetched over plain http could have been swapped on the
way; the fingerprint is what tells you it was not.

### Windows

```powershell
certutil -hashfile dms-root.crt SHA256
```

Compare (Windows prints it without colons, in lower case). Then double-click
the file → Install Certificate → Local Machine → "Place all certificates in
the following store" → **Trusted Root Certification Authorities**. Or, in an
administrator PowerShell:

```powershell
certutil -addstore -f Root dms-root.crt
```

Chrome and Edge use this store. Firefox has its own: Settings → Privacy &
Security → Certificates → View Certificates → Authorities → Import, and tick
"Trust this CA to identify websites".

### macOS

```bash
openssl x509 -in dms-root.crt -noout -fingerprint -sha256
```

```bash
sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain dms-root.crt
```

Or open the file (Keychain Access), then open the certificate there → Trust →
"When using this certificate: Always Trust". Safari and Chrome use the
keychain; Firefox as under Windows.

### Linux: Debian, Ubuntu

```bash
openssl x509 -in dms-root.crt -noout -fingerprint -sha256
```

```bash
sudo cp dms-root.crt /usr/local/share/ca-certificates/dms-root.crt
```

```bash
sudo update-ca-certificates
```

The file name must end in `.crt`. This covers curl, Python, and most
programs. Firefox and Chrome keep their own lists on Linux: import it in the
browser's certificate settings (Authorities) as well.

### Linux: Fedora

```bash
sudo cp dms-root.crt /etc/pki/ca-trust/source/anchors/dms-root.crt
```

```bash
sudo update-ca-trust
```

### iPhone and iPad

1. Open `http://<dms-name>/ca.crt` in **Safari** and allow the download
   of the profile.
2. Settings → General → VPN & Device Management → the downloaded profile →
   Install. Its details show the SHA-256 fingerprint: compare it here.
3. **Then switch trust on**, which is a separate step: Settings → General →
   About → Certificate Trust Settings → enable full trust for "Caddy Local
   Authority". Without this step the profile is installed but not trusted.

### Android

Settings → Security → Encryption & credentials → Install a certificate → CA
certificate → pick the downloaded file (the path differs a little by
manufacturer). Android warns that your traffic may be monitored and, from
then on, shows a "network may be monitored" notice: that is the normal
result of adding a CA. The certificate's details (Trusted credentials → User)
show the fingerprint.

**Browsers honour this "user" CA; many apps do not.** Chrome and Firefox
(Firefox: enable "Use third party CA certificates" in its settings) will
open DMS without a warning. An app that talks to DMS only trusts it
if its developer allowed user CAs.

### Programs: the wiki and other API clients

A program does not need the root installed system-wide. Give it the file and
point it there: `DMS_CA=/path/to/dms-root.crt` for the bundled Python
client, `curl --cacert`, `NODE_EXTRA_CA_CERTS`. See [api.md](api.md). Never
switch certificate checking off instead.

## Names

A certificate is only valid for the names it lists. First boot lists the
container's hostname, `<hostname>.lan` and its IP address.

```bash
dms tls names
```

```bash
dms tls add-name dms.home.arpa
```

```bash
dms tls remove-name dms.home.arpa
```

Each change rewrites Caddy's configuration (`/etc/caddy/dms/Caddyfile`,
never edit it by hand), has Caddy check it, and reloads Caddy. If the check
fails, nothing changes. The names are kept in `TLS_NAMES` in
`/etc/dms/dms.env`.

- **By IP address.** Works for every address in the list. When the container
  starts with an address that is not listed yet (a new DHCP lease), it is
  added by itself; old addresses stay until you remove them.
- **Tailscale.** Add the machine's short name (with MagicDNS, the same as its
  hostname, usually already listed) and its `100.x` address:
  `dms tls add-name 100.101.102.103`.
- **Full Tailscale names (`….ts.net`) are different.** Caddy never signs
  these with DMS's CA. It asks the Tailscale service in the container for
  Tailscale's own, publicly trusted certificate instead. That needs HTTPS
  certificates enabled for your tailnet (Tailscale admin console, DNS) and
  `TS_PERMIT_CERT_UID=caddy` in `/etc/default/tailscaled`, then
  `systemctl restart tailscaled caddy`. Without that, connections to the
  `.ts.net` name fail. *This path has not been tested by the author.*

A client that sends no name at all is answered with the certificate for the
address it connected to, or failing that for the first name in the list.

## What renews by itself, and what does not

| | Lifetime | Renewed |
|---|---|---|
| Root | 10 years | never; see below |
| Intermediate | 7 days | by Caddy, about 2 days before it ends |
| Site certificate | 12 hours | by Caddy, about 4 hours before it ends |

Devices trust the root, so renewals are invisible. `dms doctor` warns
when a certificate is closer to its end than it should ever get, which means
Caddy is not running properly: `journalctl -u caddy`.

The container's clock must be right: certificates this short-lived fail
quickly on a wrong clock.

## Backups and rebuilding the container

**The CA's key is never in DMS's backups.** The backups on the NFS export
hold only the database. Do not copy `/var/lib/caddy` to the NAS: anyone who can read
that share could then sign certificates your devices trust.

So a new container (rebuilt from the template) creates a **new root**. Every
device and every API client must then trust the new one, fingerprint check
included, and should have the old one removed. Browsers that visited the old
container remember for 30 days that the site is HTTPS-only (HSTS), so they
will refuse, not just warn, until the new root is installed.

### Optional: carry the CA over to a new container

Only if re-trusting on every device is worse than moving a key by hand. Do
it directly between the two containers from the Proxmox host; do not park
the files anywhere else.

On the Proxmox host, with `<old>` and `<new>` the container numbers and the
new container created and started once (so its first boot has run):

```bash
pct exec <new> -- systemctl stop caddy
```

```bash
pct exec <old> -- tar -C /var/lib/caddy/.local/share/caddy/pki/authorities -cf - local | pct exec <new> -- tar -C /var/lib/caddy/.local/share/caddy/pki/authorities -xf -
```

```bash
pct exec <new> -- chown -R caddy:caddy /var/lib/caddy/.local/share/caddy/pki
```

```bash
pct exec <new> -- sh -c 'chmod 700 /var/lib/caddy/.local/share/caddy/pki/authorities/local && chmod 600 /var/lib/caddy/.local/share/caddy/pki/authorities/local/*'
```

```bash
pct exec <new> -- rm -rf /var/lib/caddy/.local/share/caddy/certificates
```

```bash
pct exec <new> -- dms tls sync
```

```bash
pct exec <new> -- systemctl start caddy
```

Then compare: `pct exec <old> -- dms doctor` and
`pct exec <new> -- dms doctor` must show the same root SHA-256, and a
device that trusted the old container must open the new one without a
warning. Destroy the old container afterwards: two containers with the same
key is one more place to steal it from.

## If Caddy cannot open ports 80 and 443

Caddy runs as the user `caddy`, not root. Its systemd unit gives it the one
permission it needs for ports below 1024 (`AmbientCapabilities=
CAP_NET_BIND_SERVICE` and `CAP_NET_ADMIN`), and the container must have **nesting** on. If
`journalctl -u caddy` shows `listen tcp :443: bind: permission denied`:

1. On the Proxmox host, check nesting: `pct config <ctid> | grep features`
   should show `nesting=1`. If not: `pct set <ctid> --features nesting=1`,
   then `pct reboot <ctid>`.
2. If it is on and the error stays, let every user in the container open low
   ports (it is a single-purpose container, so little is lost). In the
   container:

   ```bash
   echo 'net.ipv4.ip_unprivileged_port_start=0' > /etc/sysctl.d/90-dms-ports.conf
   ```

   ```bash
   sysctl --system && systemctl restart caddy
   ```

*Tested by the author only outside Proxmox: Caddy from the template, run as
`caddy` with that single capability, opens both ports. Not tested in a real
unprivileged container, and step 2 not tested at all.*

## Caddy version, and why HTTP/3 is off

Containers run Caddy 2.11.9 from the Caddy project's own Debian package,
pinned by version and SHA-256 in `deploy/caddy-install.sh` (Debian's own
package is still 2.6.2). The installer and every update run that script; it
does nothing when that version or a newer one is already installed.

Caddy serves HTTP/1.1 and HTTP/2 only (`servers { protocols h1 h2 }` in the
Caddyfile). HTTP/3 would also need UDP port 443, and when anything else in the
container holds that port, Caddy refuses to start at all, so nothing answers
on 443 and clients see "connection refused". `dms tls sync` rewrites the
Caddyfile each time Caddy starts, so an update fixes older containers.
