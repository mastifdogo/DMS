#!/bin/sh
# First boot of a DocWiki container. Installed as /usr/local/sbin/docwiki-firstboot
# and run once by docwiki-firstboot.service, before the web and worker services.
# It gives every container its own:
#   - SSH host keys (if Proxmox didn't make them)
#   - /etc/docwiki/docwiki.env with a fresh cookie-signing key (API key left empty)
#   - database, on the container's own disk
#   - login (admin, random password, must be changed at the first login)
#   - API token for the wiki
#   - certificate authority (Caddy's), and the Caddyfile for its names
# and checks that /data is the NAS folder and writable.
# Safe to run again: it stops at once if the state file exists, and each step
# checks before it acts. Works without systemd, so it can be tried in a chroot.
set -eu

APP=docwiki
# On the container's disk, never in /data: the NAS folder outlives the
# container, and a new container would find the file and skip its own setup.
STATE=/etc/$APP/provisioned
ENV_FILE=/etc/$APP/$APP.env
ENV_EXAMPLE=/opt/$APP/$APP.env.example
DATA_DIR=/data
PASSWORD_FILE=/root/$APP-admin-password
TOKEN_FILE=/root/$APP-api-token
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

log() { echo "$APP-firstboot: $*"; }
[ -f "$STATE" ] && { log "already provisioned"; exit 0; }
[ "$(id -u)" -eq 0 ] || { log "run as root"; exit 1; }
umask 022

if command -v ssh-keygen >/dev/null 2>&1 && ! ls /etc/ssh/ssh_host_*_key >/dev/null 2>&1; then
	log "generating SSH host keys"
	ssh-keygen -A >/dev/null
fi

# --- Settings ---------------------------------------------------------------------
if [ ! -s "$ENV_FILE" ]; then
	log "writing $ENV_FILE"
	secret=$(head -c 48 /dev/urandom | base64 | tr -d '/+=\n' | cut -c1-48)
	[ ${#secret} -ge 32 ] || { log "could not generate a secret key"; exit 1; }
	install -d -m 0750 -o root -g "$APP" "$(dirname "$ENV_FILE")"
	(umask 027 && sed "s|^DOCWIKI_SECRET_KEY=.*|DOCWIKI_SECRET_KEY=$secret|" "$ENV_EXAMPLE" >"$ENV_FILE.new")
	chown root:"$APP" "$ENV_FILE.new"
	chmod 0640 "$ENV_FILE.new"
	mv "$ENV_FILE.new" "$ENV_FILE"
fi
# --- Database (on this disk; `docwiki` commands run as the docwiki user) -----------
log "creating the database"
install -d -m 0750 -o "$APP" -g "$APP" "/var/lib/$APP" "/var/lib/$APP/work"
$APP migrate >/dev/null

# --- First login ---------------------------------------------------------------------
# A random password in a root-only file. The app asks for a new one at the
# first login. If an earlier run got this far and then failed, the password
# is simply set again.
if [ ! -s "$PASSWORD_FILE" ]; then
	log "creating the login 'admin'"
	(umask 077 && $APP create-admin --username admin >"$PASSWORD_FILE.new")
	grep -q '^password: .' "$PASSWORD_FILE.new" || { log "could not create the login"; rm -f "$PASSWORD_FILE.new"; exit 1; }
	mv "$PASSWORD_FILE.new" "$PASSWORD_FILE"
fi

# --- API token for the wiki (and any other server using the API) ------------------
if [ ! -s "$TOKEN_FILE" ]; then
	log "creating the API token 'wiki'"
	$APP api-token revoke wiki >/dev/null 2>&1 || true
	(umask 077 && $APP api-token create wiki >"$TOKEN_FILE.new" 2>/dev/null)
	grep -q '^dwk_' "$TOKEN_FILE.new" || { log "could not create the API token"; rm -f "$TOKEN_FILE.new"; exit 1; }
	mv "$TOKEN_FILE.new" "$TOKEN_FILE"
fi

# --- The NAS folder -----------------------------------------------------------------
# /data must be the folder the Proxmox host bind-mounts. Nothing is created in
# it unless it is: originals never go to the container's disk. A stalled NFS
# share must not hang the boot, hence the timeouts.
uid=$(id -u "$APP")
gid=$(id -g "$APP")
host_owner="$((100000 + uid)):$((100000 + gid))"
data_state="ok"
if ! timeout 20 mountpoint -q "$DATA_DIR" 2>/dev/null; then
	data_state="not mounted"
elif ! timeout 30 runuser -u "$APP" -- sh -c "t=\$(mktemp '$DATA_DIR/.docwiki-write-test.XXXXXX') && rm -f \"\$t\"" 2>/dev/null; then
	data_state="not writable"
else
	timeout 30 runuser -u "$APP" -- mkdir -p "$DATA_DIR/consume" "$DATA_DIR/originals" "$DATA_DIR/archive" "$DATA_DIR/backups" ||
		data_state="not writable"
fi
case "$data_state" in
ok)
	log "$DATA_DIR is mounted and writable"
	;;
"not mounted")
	log "WARNING: $DATA_DIR is not a mount. DocWiki will run but store nothing until it is."
	log "  On the Proxmox host (not in this container), with <ctid> this container's number:"
	log "    pct shutdown <ctid>"
	log "    pct set <ctid> -mp0 /mnt/pve/nas/docwiki,mp=$DATA_DIR"
	log "    chown -R $host_owner /mnt/pve/nas/docwiki   # or: NAS export option 'map all users'"
	log "    pct start <ctid>"
	;;
*)
	log "WARNING: $DATA_DIR is mounted but the $APP user (UID $uid) cannot write to it."
	log "  Its owner here is $(stat -c '%U:%G (%u:%g)' "$DATA_DIR" 2>/dev/null || echo unknown)."
	log "  On the Proxmox host (not in this container), one of:"
	log "    chown -R $host_owner /mnt/pve/nas/docwiki"
	log "    or, on the NAS: set the export to map all users to the folder's owner"
	log "  If the owner shows as 'nobody' although it is set on the NAS: NFSv4 name"
	log "  mapping. Set the same Domain in /etc/idmapd.conf on the host and the NAS."
	log "  No restart needed: DocWiki retries by itself. Check with: docwiki doctor"
	;;
esac

# --- HTTPS -----------------------------------------------------------------------
# The names the certificate covers (this container's hostname, <hostname>.lan
# and its address), the Caddyfile, and Caddy's certificate authority: created
# here, in this container, never in the image. Caddy itself starts after this.
log "setting up HTTPS (certificate authority, names)"
$APP tls setup || { log "could not set up HTTPS"; exit 1; }
[ -s /var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt ] || { log "Caddy did not create its certificate authority"; exit 1; }

# /etc/motd and /etc/issue: the https address, where the root certificate is
# and its fingerprint, where the login is.
$APP motd --data-state "$data_state"

# Last, so a run that failed part-way is tried again at the next boot.
date -u +%Y-%m-%dT%H:%M:%SZ >"$STATE"
# The template may be months old: ask the updater for the newest release now.
# docwiki-update.path starts it as soon as this file appears; the Updates page
# shows how it went. Needs github.com to be reachable. The .fresh mark tells
# the updater there is nothing to back up yet, so this works before the NAS
# folder is mounted; every later update backs up first.
if [ -d "/var/lib/$APP/update-config" ]; then
	log "asking the updater to install the newest release"
	touch "/var/lib/$APP/update-status/.fresh"
	runuser -u "$APP" -- touch "/var/lib/$APP/update-config/run-now" || true
fi

first_name=$($APP tls names 2>/dev/null | head -n1)
fingerprint=$($APP tls names 2>&1 >/dev/null | sed -n 's/^root SHA-256 //p')
log "done. Web: https://$first_name/   login: admin / see $PASSWORD_FILE"
log "Root certificate: http://$first_name/ca.crt   SHA-256 $fingerprint"
