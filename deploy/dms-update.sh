#!/bin/sh
# Root updater: installs DMS's newest GitHub release. Adapted from the
# proxmox-lxc-template skill (assets/update.sh). Installed as
# /usr/local/sbin/dms-update and started by dms-update.service, which
# dms-update.timer starts every night and dms-update.path starts as soon
# as the application asks (it writes $CONFIG_DIR/run-now). It exits at once
# unless a check was asked for, or automatic updates are on and the last
# automatic check is more than 20 hours old. Otherwise it:
#
#   1. finds the latest release's tag (github.com's own redirect: no API call,
#      so GitHub's 60-an-hour API limit doesn't apply);
#   2. if it is newer than the installed version: downloads the release and
#      SHA256SUMS into a root-only cache, checks the checksum and the contents;
#   3. runs the database backup, keeps a copy of the installed program, runs
#      the release's own deploy/install.sh and restarts the services;
#   4. checks the service answers; if not, puts the copy back and restarts;
#   5. writes what happened to $STATUS_DIR/status.json for the app to show.
#
# The application runs unprivileged and only ever *asks*: it writes request
# files into CONFIG_DIR, which it owns. This script reads nothing else the
# app wrote, takes the repository from a root-owned file, and validates every
# value. POSIX sh: needs curl, sha256sum, tar.
set -eu

APP=dms
# Root-owned: where releases come from (set by the installer, never by the app).
REPO_FILE=/etc/$APP/update-repo          # one line: owner/name
CONFIG_DIR=/var/lib/$APP/update-config   # owned by $APP: run-now, auto
STATUS_DIR=/var/lib/$APP/update-status   # root:$APP 0750: status.json
CACHE_DIR=/var/cache/$APP-update         # root 0700: downloads, previous copy
LIB=/opt/$APP                            # what install.sh installs (code, venv, VERSION)
BIN=/usr/local/bin/$APP
SERVICES="$APP-web.service $APP-worker.service"
HEALTH_URL=http://127.0.0.1:8080/healthz # the app itself, behind Caddy; 200 when it works
ARCH=$(dpkg --print-architecture 2>/dev/null || echo amd64)
# The database is backed up (dms-backup: to the NFS export chosen on
# Settings → Backups) before anything is installed. If that fails (no export
# is set, or the NAS is away), nothing is installed. `dms backup` exits 3
# when no export is set, so the message can say what to do.
BACKUP_UNIT="$APP-backup.service"
# Where github.com is. Only the updater's own test changes this.
GITHUB=${DMS_UPDATE_GITHUB:-https://github.com}
MAX_BYTES=$((300 * 1024 * 1024))

log() { echo "$APP-update: $*"; }
now() { date -u +%Y-%m-%dT%H:%M:%SZ; }
json_str() { printf '"%s"' "$(printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g' | tr -d '\000-\037')"; }
STARTED=$(now)
status() { # state message [installed]
	tmp=$(mktemp "$STATUS_DIR/.status.XXXXXX")
	printf '{"state":%s,"message":%s,"current":%s,"latest":%s,"installed":%s,"started_at":%s,"finished_at":%s}\n' \
		"$(json_str "$1")" "$(json_str "$2")" "$(json_str "$CURRENT")" "$(json_str "${LATEST:-}")" \
		"$(json_str "${3:-}")" "$(json_str "$STARTED")" "$(json_str "$(case $1 in running) ;; *) now ;; esac)")" >"$tmp"
	chmod 0640 "$tmp" && chgrp "$APP" "$tmp" && mv "$tmp" "$STATUS_DIR/status.json"
	log "$2"
}

# --- Was anything asked for? ---------------------------------------------------
# A request file is deleted before acting on it: a failing update must not be
# started again and again by the .path unit.
manual=no
if [ -e "$CONFIG_DIR/run-now" ]; then rm -f "$CONFIG_DIR/run-now"; manual=yes; fi
auto=no
# "auto" holds "on" when the app's "update automatically" switch is on. Only the
# exact word counts: anything else the app might have written means off.
[ "$(head -c 8 "$CONFIG_DIR/auto" 2>/dev/null || true)" = "on" ] && auto=yes
# One automatic check a day, however often the unit is started.
stamp=$STATUS_DIR/.last-automatic
due=no
if [ "$auto" = yes ] && { [ ! -e "$stamp" ] || [ -n "$(find "$stamp" -mmin +1200 2>/dev/null)" ]; }; then due=yes; fi
if [ "$manual" = no ] && [ "$due" = no ]; then exit 0; fi
[ "$due" = yes ] && touch "$stamp"
# First boot leaves this (root-owned) mark: the database is minutes old and
# there is nothing to back up, so a new container can install the newest
# release before its NAS folder is mounted. It counts once.
fresh=no
if [ -e "$STATUS_DIR/.fresh" ]; then rm -f "$STATUS_DIR/.fresh"; fresh=yes; fi

CURRENT=$(cat "$LIB/VERSION" 2>/dev/null || echo unknown)
LATEST=""
mkdir -p "$CACHE_DIR" && chmod 0700 "$CACHE_DIR"
work=""
fail() {
	[ -n "$work" ] && rm -rf "$work"
	status error "Update failed: $*"
	exit 1
}

repo=$(head -n1 "$REPO_FILE" 2>/dev/null || true)
echo "$repo" | grep -Eq '^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$' || fail "no valid repository in $REPO_FILE"
status running "Checking GitHub for a new release of $repo…"

# --- 1. The latest release ------------------------------------------------------
# github.com answers /releases/latest with a redirect to /releases/tag/<tag>.
# It skips drafts and pre-releases, as an updater should.
head=$(curl -fsSI --max-time 30 "$GITHUB/$repo/releases/latest") || fail "GitHub could not be reached (or $repo does not exist)"
loc=$(printf '%s\n' "$head" | tr -d '\r' | sed -n 's/^[Ll]ocation: //p' | tail -n1)
LATEST=${loc##*/tag/}
echo "$LATEST" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.]+)?$' || fail "$repo has no published release (got '${loc:-nothing}')"

newer() { [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "${2#v}" "${1#v}" | sort -V | tail -n1)" = "${1#v}" ]; }
if ! newer "$LATEST" "$CURRENT"; then status ok "Up to date ($CURRENT)."; exit 0; fi

# --- 2. Download and check ------------------------------------------------------
name="$APP-$LATEST-linux-$ARCH.tar.gz"
base="$GITHUB/$repo/releases/download/$LATEST"
work="$CACHE_DIR/$LATEST"
rm -rf "$work" && mkdir -m 0700 "$work"
status running "Downloading $LATEST…"
get() { curl -fsSL --max-time 600 --max-filesize "$MAX_BYTES" -o "$2" "$1"; }
get "$base/SHA256SUMS" "$work/SHA256SUMS" || fail "could not download SHA256SUMS of $LATEST"
get "$base/$name" "$work/$name" || fail "could not download $name"
want=$(awk -v f="$name" '$2 == f || $2 == "*"f { print $1 }' "$work/SHA256SUMS")
got=$(sha256sum "$work/$name" | cut -d' ' -f1)
[ -n "$want" ] && [ "$want" = "$got" ] || fail "checksum mismatch for $name"
tar -xzf "$work/$name" -C "$work" --no-same-owner || fail "could not unpack $name"
dir="$work/$APP-$LATEST"
for f in deploy/install.sh deploy/packages.txt dms/cli.py requirements.lock; do [ -e "$dir/$f" ] || fail "the release is missing $f"; done

# --- 3. Back up, keep a copy, install, restart ----------------------------------
if [ -n "$BACKUP_UNIT" ] && [ "$fresh" = no ]; then
	status running "Backing up before installing $LATEST…"
	if ! systemctl start "$BACKUP_UNIT"; then
		if [ "$(systemctl show -p ExecMainStatus --value "$BACKUP_UNIT" 2>/dev/null)" = 3 ]; then
			fail "no backups are set up: set up an NFS export under Settings → Backups, then check again (an update installs nothing without a backup)"
		fi
		fail "the database backup to the NFS export failed (is it reachable? Settings → Backups → Test; journalctl -u dms-backup), so nothing was installed"
	fi
fi
rm -rf "$CACHE_DIR/previous-lib" "$CACHE_DIR/previous-bin"
cp -a "$LIB" "$CACHE_DIR/previous-lib"
[ -e "$BIN" ] && cp -a "$BIN" "$CACHE_DIR/previous-bin"

status running "Installing $LATEST…"
healthy() {
	i=0
	while [ $i -lt 30 ]; do
		sleep 2
		curl -fs --max-time 3 -o /dev/null "$HEALTH_URL" && return 0
		i=$((i + 1))
	done
	return 1
}
rollback() {
	rm -rf "$LIB.failed" && mv "$LIB" "$LIB.failed"
	cp -a "$CACHE_DIR/previous-lib" "$LIB"
	[ -e "$CACHE_DIR/previous-bin" ] && cp -a "$CACHE_DIR/previous-bin" "$BIN"
	rm -rf "$LIB.failed"
	systemctl daemon-reload
	# shellcheck disable=SC2086
	systemctl restart $SERVICES || true
}
# INSTALL_PACKAGES=auto: the installer adds a Debian package only if this
# release needs one that is not installed yet.
if ! (cd "$dir" && INSTALL_PACKAGES=auto DMS_UPDATE_REPO="$repo" sh deploy/install.sh); then
	rollback
	fail "the installer of $LATEST failed; $CURRENT was put back"
fi
systemctl daemon-reload
# shellcheck disable=SC2086
systemctl restart $SERVICES || true

# --- 4. Did it start? ------------------------------------------------------------
if ! healthy; then
	rollback
	fail "$LATEST did not start correctly; $CURRENT was put back"
fi
rm -rf "$work"
work=""
status ok "Installed $LATEST (was $CURRENT)." "$LATEST"
