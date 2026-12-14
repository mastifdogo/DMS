#!/bin/sh
# On the Proxmox host, as root: downloads the application's container template
# from its GitHub repository, private or public, and hands a new container the
# read-only GitHub token its updater needs, before the container first starts.
#
#   sh pve-template.sh download         # the template, into /var/lib/vz/template/cache
#   pct create <ctid> local:vztmpl/debian-13-myapp_amd64.tar.zst ...
#   sh pve-template.sh token <ctid>     # the token, into the container
#   pct start <ctid>
#
# The token is read from GITHUB_TOKEN, or asked for (not shown as it is typed).
# Use a fine-grained token with read-only access to Contents of this one
# repository. It goes only to api.github.com, never on a command line.
#
# A repository that is still private has no public download link, and fetching
# this script needs the token too:
#   curl -fsSL -H "Authorization: Bearer $GITHUB_TOKEN" -H "Accept: application/vnd.github.raw" \
#     -o pve-template.sh https://api.github.com/repos/<owner>/<repo>/contents/deploy/pve-template.sh
#
# Needs curl and perl (with JSON::PP), which every Proxmox host has.
set -eu

REPO=${REPO:-mastifdogo/DMS}                 # owner/name of the GitHub repository
APP=${APP:-dms}                         # the app's name: /etc/<app>/github-token in the container
TAG=lxc-template                          # the fixed release that carries the template
FILE=debian-13-${APP}_amd64.tar.zst
CACHE=${CACHE:-/var/lib/vz/template/cache}
API=https://api.github.com

die() { echo "pve-template: $*" >&2; exit 1; }
usage() { sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

token() {
	t=${GITHUB_TOKEN:-}
	if [ -z "$t" ]; then
		[ -t 0 ] || die "set GITHUB_TOKEN (a read-only GitHub token for $REPO)"
		printf 'GitHub token for %s (not shown): ' "$REPO" >&2
		stty -echo 2>/dev/null || true
		IFS= read -r t || true
		stty echo 2>/dev/null || true
		echo >&2
	fi
	t=$(printf '%s' "$t" | tr -d ' \t\r\n')
	printf '%s' "$t" | grep -Eqx '[A-Za-z0-9_]{20,255}' || die "that doesn't look like a GitHub token (github_pat_... or ghp_...)"
	TOKEN=$t
}

# A header file, so the token is never on a command line.
auth_file() {
	AUTH=$(mktemp)
	trap 'rm -f "$AUTH"' EXIT
	(umask 077 && printf 'Authorization: Bearer %s\n' "$TOKEN" >"$AUTH")
}

download() {
	token
	auth_file
	tmp=$(mktemp -d)
	trap 'rm -f "$AUTH"; rm -rf "$tmp"' EXIT
	code=$(curl -sS -o "$tmp/release.json" -w '%{http_code}' --max-time 30 -H @"$AUTH" \
		-H 'Accept: application/vnd.github+json' "$API/repos/$REPO/releases/tags/$TAG") || die "GitHub could not be reached"
	case $code in
	200) ;;
	401) die "GitHub refused the token (expired or deleted?)" ;;
	404) die "$REPO has no $TAG release, or the token can't read $REPO (it needs Contents: read)" ;;
	*) die "GitHub answered $code" ;;
	esac
	asset_id() { perl -MJSON::PP -e 'my $r = decode_json(do { local $/; <STDIN> }); for (@{$r->{assets}}) { if ($_->{name} eq $ARGV[0]) { print $_->{id}; last } }' "$1" <"$tmp/release.json"; }
	tid=$(asset_id "$FILE")
	sid=$(asset_id SHA256SUMS)
	[ -n "$tid" ] || die "the $TAG release of $REPO has no $FILE"
	get() { curl -fSL --progress-bar --max-time 3600 -H @"$AUTH" -H 'Accept: application/octet-stream' -o "$2" "$API/repos/$REPO/releases/assets/$1"; }
	echo "Downloading $FILE from $REPO..."
	get "$tid" "$tmp/$FILE" || die "the download failed"
	if [ -n "$sid" ]; then
		get "$sid" "$tmp/SHA256SUMS" 2>/dev/null || die "could not download SHA256SUMS"
		want=$(awk -v f="$FILE" '$2 == f || $2 == "*"f { print $1 }' "$tmp/SHA256SUMS")
		got=$(sha256sum "$tmp/$FILE" | cut -d' ' -f1)
		[ -n "$want" ] && [ "$want" = "$got" ] || die "checksum mismatch: the download is not what the release lists"
		echo "Checksum matches."
	fi
	mkdir -p "$CACHE"
	mv "$tmp/$FILE" "$CACHE/$FILE"
	chmod 0644 "$CACHE/$FILE"
	echo "Saved $CACHE/$FILE"
	echo "Create the container from local:vztmpl/$FILE, then: sh $0 token <ctid>"
}

give_token() {
	ctid=${1:-}
	echo "$ctid" | grep -Eqx '[0-9]{3,9}' || die "usage: $0 token <ctid>"
	pct config "$ctid" >/dev/null 2>&1 || die "there is no container $ctid"
	token
	if pct status "$ctid" | grep -q running; then
		printf '%s\n' "$TOKEN" | pct exec "$ctid" -- sh -c "umask 077 && mkdir -p /etc/$APP && cat >/etc/$APP/github-token.tmp && mv /etc/$APP/github-token.tmp /etc/$APP/github-token"
		echo "Saved the token in container $ctid. Its Updates page's Check now uses it."
		return
	fi
	# Stopped (just created): write into its root filesystem, owned by the
	# container's root (a mapped uid in an unprivileged container).
	pct mount "$ctid" >/dev/null
	root=/var/lib/lxc/$ctid/rootfs
	rc=0
	(
		set -e
		[ -d "$root/etc" ] || exit 1
		owner=$(stat -c '%u:%g' "$root/etc")
		[ -d "$root/etc/$APP" ] || { mkdir "$root/etc/$APP"; chown "$owner" "$root/etc/$APP"; chmod 0755 "$root/etc/$APP"; }
		[ ! -L "$root/etc/$APP" ] && [ ! -L "$root/etc/$APP/github-token" ] || exit 1
		(umask 077 && printf '%s\n' "$TOKEN" >"$root/etc/$APP/github-token")
		chown "$owner" "$root/etc/$APP/github-token"
		chmod 0600 "$root/etc/$APP/github-token"
	) || rc=$?
	pct unmount "$ctid" >/dev/null || true
	[ "$rc" = 0 ] || die "could not write the token into container $ctid"
	echo "Saved the token in container $ctid. Start it: first boot installs the newest release with it."
}

[ "$(id -u)" = 0 ] || die "run this as root on the Proxmox host"
case ${1:-} in
download) download ;;
token) shift; give_token "$@" ;;
*) usage ;;
esac
