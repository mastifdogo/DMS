#!/bin/sh
# Installs Caddy from its own GitHub release (the .deb the Caddy project
# publishes), pinned by version and SHA-256, instead of Debian's much older
# package. Installed beside the app's installer and run by it, by the
# template build (inside the image) and so by every update. Safe to run
# again: it does nothing when this version or a newer one is installed.
#
#   sh caddy-install.sh            install or upgrade to CADDY_VERSION
#   sh caddy-install.sh --check    exit 0 when this version (or newer) is installed
#
# To move to a newer Caddy: change CADDY_VERSION and both SHA-256 lines
# (sha256sum of caddy_<version>_linux_<arch>.deb from
# https://github.com/caddyserver/caddy/releases, after checking it against
# that release's caddy_<version>_checksums.txt).
set -eu

CADDY_VERSION=2.11.9
CADDY_SHA256_amd64=bbea4aeaadc86b233c168cc33bad9daa1cbce756dc08949b783b45398f8e65cb
CADDY_SHA256_arm64=a226cafaddf2db7f392d232cecccc8b3bfaf8b2919f65d80e5e6aed15a97fe66
URL=${CADDY_DEB_URL:-https://github.com/caddyserver/caddy/releases/download/v$CADDY_VERSION}

die() { echo "caddy-install: $*" >&2; exit 1; }

# The installed version, e.g. 2.6.2 (Debian's prints "v2.6.2"), or nothing.
# /usr/bin/caddy is the one the units run.
installed() {
	[ -x /usr/bin/caddy ] || return 0
	/usr/bin/caddy version 2>/dev/null | awk '{ print $1 }' | sed 's/^v//; s/[-+~].*//'
}

# Whether version $1 is at least $2 (both x.y.z).
at_least() {
	[ "$(printf '%s\n%s\n' "$1" "$2" | sort -t. -k1,1n -k2,2n -k3,3n | head -n1)" = "$2" ]
}

have=$(installed)
if [ -n "$have" ] && at_least "$have" "$CADDY_VERSION"; then
	[ "${1:-}" = --check ] || echo "caddy-install: Caddy $have is installed"
	exit 0
fi
[ "${1:-}" = --check ] && exit 1

[ "$(id -u)" -eq 0 ] || die "run as root"
arch=$(dpkg --print-architecture)
case $arch in
amd64) sha=$CADDY_SHA256_amd64 ;;
arm64) sha=$CADDY_SHA256_arm64 ;;
*) die "no Caddy package pinned for $arch" ;;
esac
command -v curl >/dev/null 2>&1 || die "curl is needed to download Caddy"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
deb=$tmp/caddy_${CADDY_VERSION}_linux_$arch.deb
echo "caddy-install: downloading Caddy $CADDY_VERSION${have:+ (replacing $have)}"
curl -fsSL --retry 3 -o "$deb" "$URL/caddy_${CADDY_VERSION}_linux_$arch.deb" || die "could not download Caddy $CADDY_VERSION"
echo "$sha  $deb" | sha256sum -c - >/dev/null 2>&1 || die "the Caddy package does not match its pinned SHA-256; nothing was installed"
# Replaces Debian's caddy package if it is there (same name, higher version).
# Its post-install starts caddy.service only where systemd runs; the app's
# drop-in points that unit at the app's Caddyfile.
DEBIAN_FRONTEND=noninteractive dpkg -i --force-confdef --force-confold "$deb" </dev/null >/dev/null || die "dpkg could not install Caddy $CADDY_VERSION"
echo "caddy-install: Caddy $(installed) installed"
