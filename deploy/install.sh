#!/bin/sh
# Installs DMS on Debian 13 from an unpacked release (this script's parent
# folder). The LXC template build runs this inside the image; run it yourself
# for a manual install or to upgrade an existing one:
#
#   tar -xzf dms-<version>-linux-amd64.tar.gz && cd dms-<version>
#   INSTALL_PACKAGES=1 sh deploy/install.sh      # first install: also apt-installs what is needed
#   dms-firstboot                            # first install only: login, keys, database
#   systemctl restart dms-web dms-worker dms-backup.timer caddy
#
# Upgrading an existing install is the same two first lines (INSTALL_PACKAGES=1
# when the new release needs a new Debian package, as the first HTTPS release
# does for caddy); it restarts the services itself.
#
# It downloads the Python dependencies from PyPI, every one pinned by hash in
# requirements.lock. It writes no secrets: those are made by dms-firstboot.
set -eu

APP=dms
APP_UID=${APP_UID:-990} # fixed, so the host can chown the NAS folder to 100000 + this
PREFIX=/opt/$APP
STATE_DIR=/var/lib/$APP
CONF_DIR=/etc/$APP
DATA_DIR=/data

log() { echo "$APP install: $*"; }
die() { echo "$APP install: ERROR: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root"
src=$(cd "$(dirname "$0")/.." && pwd)
for f in dms/cli.py prompts requirements.lock deploy/packages.txt deploy/dms-firstboot.sh; do
	[ -e "$src/$f" ] || die "$src/$f is missing: run this from an unpacked release"
done

# --- An install from before 0.6.0, under the application's former name ------------
# Everything it owned is renamed in place, once: the user (same UID, so the
# NAS folder's ownership still fits), settings, database, folders and units.
# Documents, logins, tokens and the HTTPS certificate authority are kept.
# This is the only place that still knows the former name.
OLD=docwiki
migrated=no
if [ "$OLD" != "$APP" ] && { getent passwd "$OLD" >/dev/null || [ -d "/etc/$OLD" ]; } && [ ! -e "$CONF_DIR/$APP.env" ]; then
	log "renaming the existing install to $APP"
	migrated=yes
	if [ -d /run/systemd/system ]; then
		for unit in web.service worker.service backup.timer update.timer update.path update.service backup.service; do
			systemctl disable --now "$OLD-$unit" >/dev/null 2>&1 || true
		done
		systemctl stop caddy.service >/dev/null 2>&1 || true
	fi
	find /etc/systemd/system -name "$OLD-*" -prune -exec rm -rf {} +
	rm -f "/etc/systemd/system/caddy.service.d/$OLD.conf"
	rm -f "/usr/local/bin/$OLD" "/usr/local/sbin/$OLD-firstboot" "/usr/local/sbin/$OLD-update"
	rm -rf "/opt/$OLD" "/var/cache/$OLD-update" "/var/tmp/$OLD"
	if getent group "$OLD" >/dev/null && ! getent group "$APP" >/dev/null; then groupmod -n "$APP" "$OLD"; fi
	if getent passwd "$OLD" >/dev/null && ! getent passwd "$APP" >/dev/null; then
		usermod -l "$APP" -d "$STATE_DIR" -c "DMS" "$OLD"
	fi
	if [ -d "/var/lib/$OLD" ] && [ ! -e "$STATE_DIR" ]; then mv "/var/lib/$OLD" "$STATE_DIR"; fi
	for tail in "" -wal -shm; do
		if [ -e "$STATE_DIR/$OLD.db$tail" ]; then mv "$STATE_DIR/$OLD.db$tail" "$STATE_DIR/$APP.db$tail"; fi
	done
	if [ -d "/etc/$OLD" ] && [ ! -e "$CONF_DIR" ]; then mv "/etc/$OLD" "$CONF_DIR"; fi
	if [ -f "$CONF_DIR/$OLD.env" ]; then
		# The settings' names (FORMERNAME_X -> DMS_X) and any path that held the name.
		old_upper=$(echo "$OLD" | tr '[:lower:]' '[:upper:]')
		sed -e "s/^${old_upper}_/DMS_/" -e "/^#/ s/$OLD/$APP/g" -e "/^#/ s/$OLD/DMS/Ig" -e "s#/$OLD\\([/.]\\|\$\\)#/$APP\\1#g" -e "s#/$APP/$OLD\\.db#/$APP/$APP.db#g" \
			"$CONF_DIR/$OLD.env" >"$CONF_DIR/$APP.env.new"
		chown --reference="$CONF_DIR/$OLD.env" "$CONF_DIR/$APP.env.new"
		chmod --reference="$CONF_DIR/$OLD.env" "$CONF_DIR/$APP.env.new"
		mv "$CONF_DIR/$APP.env.new" "$CONF_DIR/$APP.env"
		rm -f "$CONF_DIR/$OLD.env"
	fi
	if [ -d "/etc/caddy/$OLD" ] && [ ! -e "/etc/caddy/$APP" ]; then
		mv "/etc/caddy/$OLD" "/etc/caddy/$APP"
		if [ -f "/etc/caddy/$APP/Caddyfile" ]; then sed -i "s#/etc/caddy/$OLD/#/etc/caddy/$APP/#g; /^#/ s/$OLD/$APP/Ig" "/etc/caddy/$APP/Caddyfile"; fi
	fi
	for name in admin-password api-token; do
		if [ -e "/root/$OLD-$name" ]; then mv "/root/$OLD-$name" "/root/$APP-$name"; fi
	done
	# Earlier backups on the NAS, so the restore steps find them under one name.
	if timeout 20 mountpoint -q "$DATA_DIR" 2>/dev/null; then
		for backup in "$DATA_DIR"/backups/"$OLD"-*.db; do
			[ -e "$backup" ] || continue
			timeout 30 runuser -u "$APP" -- mv "$backup" "$DATA_DIR/backups/$APP-${backup##*/"$OLD"-}" || true
		done
	fi
fi

# INSTALL_PACKAGES=1: always. =auto (the updater): only when this release
# needs a Debian package that is not installed yet, so an ordinary update
# does not depend on Debian's servers.
want_packages=${INSTALL_PACKAGES:-0}
if [ "$want_packages" = auto ]; then
	want_packages=0
	for pkg in $(grep -v '^#' "$src/deploy/packages.txt"); do
		dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q "install ok installed" || { want_packages=1; log "this release needs the Debian package $pkg"; }
	done
fi
if [ "$want_packages" = 1 ]; then
	log "installing Debian packages"
	export DEBIAN_FRONTEND=noninteractive
	apt-get update -q
	# shellcheck disable=SC2046
	apt-get install -y -q --no-install-recommends $(grep -v '^#' "$src/deploy/packages.txt")
fi
# Caddy: the Caddy project's own package, pinned by version and checksum
# (deploy/caddy-install.sh), not Debian's much older one. An install that has
# a Caddy already keeps it if the download fails, and is upgraded next time.
if ! sh "$src/deploy/caddy-install.sh"; then
	command -v caddy >/dev/null || die "Caddy could not be installed (deploy/caddy-install.sh)"
	log "WARNING: Caddy was not upgraded; the installed one is kept"
fi
install -D -m 0755 "$src/deploy/caddy-install.sh" /usr/local/share/$APP/caddy-install.sh
for tool in python3 tesseract ocrmypdf pdftoppm pdftotext gs sqlite3 caddy openssl smbd smbpasswd pdbedit; do
	command -v "$tool" >/dev/null || die "$tool is not installed (run with INSTALL_PACKAGES=1, or see deploy/packages.txt)"
done
python3 -c 'import ensurepip, venv' 2>/dev/null || die "python3-venv is not installed"

# --- The service user: the same UID and GID everywhere --------------------------
if ! getent group "$APP" >/dev/null; then
	groupadd --system --gid "$APP_UID" "$APP"
fi
if ! getent passwd "$APP" >/dev/null; then
	useradd --system --uid "$APP_UID" --gid "$APP" --home-dir "$STATE_DIR" --no-create-home \
		--shell /usr/sbin/nologin --comment "DMS" "$APP"
fi
[ "$(id -u "$APP")" = "$APP_UID" ] || log "WARNING: user $APP has UID $(id -u "$APP"), not $APP_UID; the documented chown 100990 on the Proxmox host will not match"

# --- Code, prompts and the pinned virtualenv -------------------------------------
log "installing the application to $PREFIX"
install -d -m 0755 "$PREFIX"
rm -rf "$PREFIX/dms" "$PREFIX/prompts"
cp -R "$src/dms" "$src/prompts" "$PREFIX/"
install -m 0644 "$src/requirements.lock" "$PREFIX/requirements.lock"
install -m 0644 "$src/deploy/dms.env.example" "$PREFIX/dms.env.example"
# The installed version, as a release tag: the updater compares it with GitHub's.
echo "v$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$src/dms/__init__.py")" >"$PREFIX/VERSION"
grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+' "$PREFIX/VERSION" || die "could not tell the version from dms/__init__.py"
find "$PREFIX/dms" -name __pycache__ -type d -prune -exec rm -rf {} +

# Rebuilt only when the lock file changed, so an upgrade that only changes
# code needs no network.
lock_sum=$(sha256sum "$PREFIX/requirements.lock" | cut -d' ' -f1)
if [ ! -x "$PREFIX/venv/bin/python" ] || [ "$(cat "$PREFIX/venv/.lock-sha256" 2>/dev/null)" != "$lock_sum" ]; then
	log "building the virtualenv from requirements.lock (hash-checked downloads from PyPI)"
	python3 -m venv --clear "$PREFIX/venv"
	"$PREFIX/venv/bin/pip" install --quiet --no-cache-dir --disable-pip-version-check --no-input \
		--require-hashes --only-binary=:all: -r "$PREFIX/requirements.lock"
	# pip has done its job; the running app never needs it. (A later upgrade
	# rebuilds the venv, pip included, when the lock file changes.)
	"$PREFIX/venv/bin/python" -m pip uninstall --quiet --yes --disable-pip-version-check pip
	echo "$lock_sum" >"$PREFIX/venv/.lock-sha256"
fi
# The app itself is not pip-installed: the venv just finds it in $PREFIX.
site=$("$PREFIX/venv/bin/python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
echo "$PREFIX" >"$site/$APP.pth"
# Byte-compile now: the service user cannot write next to the code.
"$PREFIX/venv/bin/python" -m compileall -q "$PREFIX/dms"
chown -R root:root "$PREFIX"

cat >/usr/local/bin/$APP <<WRAPPER
#!/bin/sh
exec $PREFIX/venv/bin/python -m dms.cli "\$@"
WRAPPER
chmod 0755 /usr/local/bin/$APP

# --- Folders ------------------------------------------------------------------------
install -d -m 0750 -o root -g "$APP" "$CONF_DIR"
install -d -m 0750 -o "$APP" -g "$APP" "$STATE_DIR" "$STATE_DIR/work"
# Only the mount point. Owned by root and not writable by the service user,
# so while the NAS folder is not mounted nothing can be written here.
[ -d "$DATA_DIR" ] || install -d -m 0755 -o root -g root "$DATA_DIR"

# --- First-boot setup and systemd units ---------------------------------------------
install -m 0755 "$src/deploy/dms-firstboot.sh" /usr/local/sbin/dms-firstboot
# The updater: a root program that installs new releases from GitHub. The app
# only asks for a check (a file in update-config, which it owns) and reads
# the result (status.json in update-status, which only root writes).
install -m 0755 "$src/deploy/dms-update.sh" /usr/local/sbin/dms-update
install -d -m 0750 -o "$APP" -g "$APP" "$STATE_DIR/update-config"
install -d -m 0750 -o root -g "$APP" "$STATE_DIR/update-status"
install -d -m 0700 -o root -g root "/var/cache/$APP-update"
# The same arrangement for the certificate's names: the app asks in
# tls-config, root (dms-tls.service) applies and reports in update-status.
install -d -m 0750 -o "$APP" -g "$APP" "$STATE_DIR/tls-config"
# And for the Samba share: the app asks in smb-config, root (dms-smb.service)
# writes smb.conf and the password and reports in update-status. The share's
# folders of links are kept by the worker in smb-view.
install -d -m 0750 -o "$APP" -g "$APP" "$STATE_DIR/smb-config" "$STATE_DIR/smb-view"
# Where releases come from. Root's file: the app cannot change it. A fork
# sets DMS_UPDATE_REPO when installing; an existing choice is kept.
if [ -n "${DMS_UPDATE_REPO:-}" ] || [ ! -s "$CONF_DIR/update-repo" ]; then
	echo "${DMS_UPDATE_REPO:-mastifdogo/DMS}" >"$CONF_DIR/update-repo"
fi
chown root:"$APP" "$CONF_DIR/update-repo" && chmod 0644 "$CONF_DIR/update-repo"

units="dms-firstboot.service dms-web.service dms-worker.service dms-backup.service dms-backup.timer dms-update.service dms-update.timer dms-update.path dms-tls.service dms-tls.path dms-smb.service dms-smb.path"
for unit in $units; do
	install -m 0644 "$src/deploy/systemd/$unit" "/etc/systemd/system/$unit"
done
for unit in dms-web dms-worker; do
	install -d "/etc/systemd/system/$unit.service.d"
	install -m 0644 "$src/deploy/systemd/after-firstboot.conf" "/etc/systemd/system/$unit.service.d/firstboot.conf"
done
# Caddy: its own unit from Debian, with our Caddyfile and ordering. The
# Caddyfile and the certificate authority are made at first boot, not here:
# nothing in this script may run caddy.
install -d /etc/systemd/system/caddy.service.d
install -m 0644 "$src/deploy/systemd/caddy-dms.conf" /etc/systemd/system/caddy.service.d/dms.conf
install -d -m 0755 /etc/caddy/dms
if command -v systemctl >/dev/null 2>&1; then
	[ -d /run/systemd/system ] && systemctl daemon-reload
	systemctl enable dms-firstboot.service dms-web.service dms-worker.service dms-backup.timer \
		dms-update.timer dms-update.path dms-tls.path dms-smb.path caddy.service >/dev/null 2>&1 ||
		log "WARNING: could not enable the systemd units"
fi
# Samba: DMS's smb.conf with no shares and smbd off on a new install; an
# install already set up on Settings → Samba share keeps its settings.
"/usr/local/bin/$APP" smb setup || log "WARNING: could not set up Samba"

log "installed $("/usr/local/bin/$APP" --version)"
if [ -f "$CONF_DIR/provisioned" ]; then
	# An existing install: bring it up to date. Idempotent; on an install from
	# before HTTPS it creates the certificate authority, moves the app to
	# 127.0.0.1 and prints the new address and the root's fingerprint.
	"/usr/local/bin/$APP" upgrade-tls
	if [ -d /run/systemd/system ]; then
		systemctl restart dms-web dms-worker
		if [ "$migrated" = yes ]; then systemctl restart caddy.service; "/usr/local/bin/$APP" motd >/dev/null 2>&1 || true; fi
		# A Caddy that had stopped (it could not open a port, say) starts with
		# the new configuration.
		systemctl is-active --quiet caddy.service || systemctl restart caddy.service || log "WARNING: Caddy did not start: journalctl -u caddy"
		# Newly installed timers and the updater's trigger start without a reboot.
		systemctl start dms-backup.timer dms-update.timer dms-update.path dms-tls.path dms-smb.path || true
		log "upgraded and restarted. Check with: dms doctor"
	fi
elif [ -d /run/systemd/system ]; then
	log "new install: now run  dms-firstboot && systemctl restart dms-web dms-worker dms-backup.timer caddy"
fi
