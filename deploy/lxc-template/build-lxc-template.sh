#!/usr/bin/env bash
# Builds the DMS Proxmox LXC template: a Debian rootfs (.tar.zst) with the
# OCR tools and the app pre-installed.
#
# Run as root on Debian or Ubuntu (a Proxmox host works too):
#   apt install mmdebstrap zstd debian-archive-keyring
#   deploy/make-release.sh v0.1.0
#   sudo deploy/lxc-template/build-lxc-template.sh --release dist/dms-v0.1.0-linux-amd64.tar.gz
#
# The template holds no secrets: no SSH host keys, machine-id, env file,
# database, login, API key or certificate authority. Each container makes its
# own at first boot
# (dms-firstboot).
set -euo pipefail

APP=dms
APP_USER_UID=990 # fixed, so the NAS folder can be chown'ed for it on the host (100990)
# --variant=apt installs almost nothing, so everything is listed, including
# what a person notices only when it is missing:
#   systemd-sysv  init          login     the console's login prompt (not default from Debian 13)
#   dbus          systemctl     iproute2, ifupdown, isc-dhcp-client   Proxmox's network setup
BASE_PACKAGES=(systemd-sysv dbus login iproute2 iputils-ping ifupdown isc-dhcp-client openssh-server
	ca-certificates curl less nano procps tzdata)
# Units to enable in the image.
UNITS=(dms-firstboot.service dms-web.service dms-worker.service dms-backup.timer caddy.service
	dms-update.timer dms-update.path dms-tls.path dms-smb.path)
# OCR languages whose data must be in the image.
LANGS=(eng fra osd)
# Files that must exist in the finished image; the build fails if one is missing.
REQUIRE=(usr/bin/login sbin/init usr/sbin/sshd usr/bin/tesseract usr/bin/ocrmypdf usr/bin/pdftoppm
	usr/bin/pdftotext usr/bin/gs usr/bin/unpaper usr/bin/pngquant usr/bin/sqlite3 usr/bin/caddy usr/bin/openssl
	usr/sbin/smbd usr/bin/smbpasswd usr/bin/pdbedit usr/bin/testparm etc/systemd/system/dms-smb.service
	etc/samba/smb.conf etc/samba/dms-users.map
	etc/systemd/system/caddy.service.d/dms.conf
	opt/dms/venv/bin/python opt/dms/venv/bin/uvicorn opt/dms/prompts
	usr/local/bin/dms usr/local/sbin/dms-firstboot usr/local/sbin/dms-update etc/dms/update-repo
	opt/dms/VERSION)
# Run inside the finished image as the service user: OCRs a generated page in
# English and French, makes the searchable PDF and indexes it.
SMOKE_TEST="/usr/local/bin/dms selftest"

SUITE=trixie # Debian 13
ARCH=amd64
MIRROR=http://deb.debian.org/debian
SECURITY_MIRROR=http://security.debian.org/debian-security
OUT_DIR=""
RELEASE=""
VERSION=""

usage() {
	cat <<USAGE
Usage: $0 --release FILE [options]

  --release FILE   the release tarball from deploy/make-release.sh
  --suite NAME     Debian release to build on (default: $SUITE)
  --arch ARCH      amd64 (default) or arm64
  --mirror URL     Debian mirror (default: $MIRROR)
  --security-mirror URL   (default: $SECURITY_MIRROR)
  --version V      version in the file name (default: from the tarball's name)
  --out DIR        output directory (default: ./dist)

Behind a proxy: https_proxy is passed on to apt and to the app's installer.
If the proxy re-signs TLS, set BUILD_CA_BUNDLE to its CA bundle and use
https:// mirrors. Neither ends up in the image.
USAGE
}
die() { echo "ERROR: $*" >&2; exit 1; }
log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }

while [ $# -gt 0 ]; do
	case "$1" in
	--release) RELEASE=${2:?}; shift ;;
	--suite) SUITE=${2:?}; shift ;;
	--arch) ARCH=${2:?}; shift ;;
	--mirror) MIRROR=${2:?}; shift ;;
	--security-mirror) SECURITY_MIRROR=${2:?}; shift ;;
	--version) VERSION=${2:?}; shift ;;
	--out) OUT_DIR=${2:?}; shift ;;
	-h | --help) usage; exit 0 ;;
	*) usage >&2; die "unknown option: $1" ;;
	esac
	shift
done

[ "$(id -u)" -eq 0 ] || die "run as root (mmdebstrap runs the install inside the image)"
command -v mmdebstrap >/dev/null || die "mmdebstrap not found: apt install mmdebstrap zstd"
command -v zstd >/dev/null || die "zstd not found: apt install zstd"
[ -f "$RELEASE" ] || die "--release FILE is required (make it with deploy/make-release.sh)"
case "$SUITE" in
trixie) OS_VERSION=13 ;;
*) die "unsupported --suite $SUITE (add its version number here once it has been tested)" ;;
esac
case "$ARCH" in amd64 | arm64) ;; *) die "unsupported --arch $ARCH" ;; esac

OUT_DIR=${OUT_DIR:-$PWD/dist}
[ -n "$VERSION" ] || VERSION=$(basename "$RELEASE" | sed -n "s/^$APP-\(.*\)-linux-.*$/\1/p")
[ -n "$VERSION" ] || die "can't tell the version from $RELEASE; pass --version"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
stage="$work/release"
mkdir -p "$stage"
tar -xzf "$RELEASE" -C "$stage" --strip-components=1
for f in deploy/install.sh deploy/packages.txt deploy/dms-firstboot.sh; do
	[ -f "$stage/$f" ] || die "$RELEASE has no $f"
done
# The app's Debian packages come from the release, so the template and a
# manual install can never disagree about them.
mapfile -t APP_PACKAGES < <(grep -Ev '^\s*(#|$)' "$stage/deploy/packages.txt")
PACKAGES=("${BASE_PACKAGES[@]}" "${APP_PACKAGES[@]}")
for p in "${PACKAGES[@]}"; do
	case "$p" in nfs-common | nfs-kernel-server | autofs) die "$p must not be in the image: the container never mounts NFS" ;; esac
done

# Sources name Debian's keyring explicitly, so the build works on any host:
# apt on an Ubuntu machine doesn't trust Debian's keys by default, and an
# old keyring doesn't know a new release's. The keyring package also goes in
# the image so the same path resolves inside containers.
keyring=/usr/share/keyrings/debian-archive-keyring.gpg
[ -s "$keyring" ] || keyring=/usr/share/keyrings/debian-archive-keyring.pgp
[ -s "$keyring" ] || die "Debian's archive keyring not found on this machine: apt install debian-archive-keyring (from the release being built)"
sources=(
	"deb [signed-by=$keyring] $MIRROR $SUITE main"
	"deb [signed-by=$keyring] $MIRROR $SUITE-updates main"
	"deb [signed-by=$keyring] $SECURITY_MIRROR $SUITE-security main"
)
pkg_list=$(IFS=,; echo "${PACKAGES[*]},debian-archive-keyring")

apt_opts=()
proxy=${https_proxy:-${HTTPS_PROXY:-}}
[ -z "$proxy" ] || apt_opts+=("--aptopt=Acquire::https::Proxy \"$proxy\"")
ca_bundle=${BUILD_CA_BUNDLE:-}
if [ -n "$ca_bundle" ]; then
	[ -s "$ca_bundle" ] || die "BUILD_CA_BUNDLE=$ca_bundle not found"
	apt_opts+=("--aptopt=Acquire::https::CAInfo \"$ca_bundle\"")
fi

name="debian-$OS_VERSION-${APP}_${VERSION}_$ARCH.tar.zst"
mkdir -p "$OUT_DIR"
output="$OUT_DIR/$name"

# --- In-image customisation (runs on the build host; $1 is the image's root) ------
cat >"$work/customize.sh" <<CUSTOMIZE
#!/bin/sh
set -eu
root=\$1
# A clean environment: nothing from the build machine's own (proxy settings,
# certificate paths, HOME) leaks into what runs in the image.
in_root() { chroot "\$root" env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8 "\$@"; }
# Checked from inside the image: a symlink with an absolute target would
# otherwise be followed on this machine and look missing.
need() { in_root test -e "/\$1" || { echo "the image is missing /\$1" >&2; exit 1; }; }

mkdir -p "\$root/opt/$APP-release"
cp -R "$stage/." "\$root/opt/$APP-release/"

# The app, installed by its own installer (the one a manual install uses).
# It downloads the Python packages pinned by hash in requirements.lock, so
# the image gets name resolution (and the build's proxy, if any) for this
# step only.
made_resolv=0
if [ ! -s "\$root/etc/resolv.conf" ]; then cp /etc/resolv.conf "\$root/etc/resolv.conf"; made_resolv=1; fi
net_env="APP_UID=$APP_USER_UID"
[ -z "$proxy" ] || net_env="\$net_env https_proxy=$proxy HTTPS_PROXY=$proxy"
if [ -n "$ca_bundle" ]; then
	cp "$ca_bundle" "\$root/opt/$APP-release/build-ca.crt"
	net_env="\$net_env PIP_CERT=/opt/$APP-release/build-ca.crt CURL_CA_BUNDLE=/opt/$APP-release/build-ca.crt"
fi
in_root env \$net_env sh /opt/$APP-release/deploy/install.sh
if [ "\$made_resolv" = 1 ]; then rm -f "\$root/etc/resolv.conf"; fi
rm -rf "\$root/opt/$APP-release"
in_root sh /usr/local/share/$APP/caddy-install.sh --check || { echo "the image does not have the pinned Caddy" >&2; exit 1; }

cat >"\$root/etc/motd" <<'MOTD'

  DMS: first-boot setup has not finished yet.
  Check:  systemctl status dms-firstboot
          journalctl -u dms-firstboot

MOTD

# What a person finds missing only on their own server: check it now.
for f in ${REQUIRE[*]}; do need "\$f"; done
for lang in ${LANGS[*]}; do
	in_root sh -c "ls /usr/share/tesseract-ocr/*/tessdata/\$lang.traineddata >/dev/null 2>&1" ||
		{ echo "the image has no Tesseract data for '\$lang'" >&2; exit 1; }
done
for u in ${UNITS[*]}; do
	in_root systemctl is-enabled "\$u" >/dev/null || { echo "\$u is not enabled in the image" >&2; exit 1; }
done
[ "\$(in_root id -u $APP)" = "$APP_USER_UID" ] || { echo "user $APP does not have UID $APP_USER_UID" >&2; exit 1; }
[ "\$(in_root id -g $APP)" = "$APP_USER_UID" ] || { echo "group $APP does not have GID $APP_USER_UID" >&2; exit 1; }
# The image must not be able to mount NFS itself.
if in_root sh -c 'command -v mount.nfs || command -v mount.nfs4' >/dev/null 2>&1; then
	echo "the image contains an NFS client; the container must never mount NFS" >&2; exit 1
fi
# And that it runs: the same binaries, user and libraries the container will have.
in_root runuser -u $APP -- sh -c 'cd /tmp && $SMOKE_TEST' || { echo "the smoke test failed inside the image" >&2; exit 1; }

# Samba is installed but off until it is switched on in Settings, with
# DMS's own smb.conf (no shares yet) and no NetBIOS.
in_root grep -q "^# Written by DMS" /etc/samba/smb.conf || { echo "/etc/samba/smb.conf is not DMS's" >&2; exit 1; }
in_root testparm -s /etc/samba/smb.conf >/dev/null 2>&1 || { echo "testparm refuses /etc/samba/smb.conf" >&2; exit 1; }
# The Documents share follows links into /data ("wide links"): without the
# widelinks module smbd refuses every connection to it. fake_perms leaves the
# permission check to the NAS (an export that maps all users shows its files
# as someone else's, and Samba would refuse them).
for module in widelinks fake_perms; do
	in_root sh -c "ls /usr/lib/*/samba/vfs/\$module.so" >/dev/null 2>&1 || { echo "the image has no Samba \$module module (samba-vfs-modules)" >&2; exit 1; }
done
for u in smbd.service nmbd.service; do
	if in_root systemctl is-enabled "\$u" >/dev/null 2>&1; then echo "\$u must be off in the image" >&2; exit 1; fi
done
[ "\$(in_root id -un caddy)" = caddy ] || { echo "the image has no caddy user" >&2; exit 1; }
# Caddy's unit must be the one that lets it open ports 80 and 443 as its own user.
in_root sh -c 'grep -q "^AmbientCapabilities=.*CAP_NET_BIND_SERVICE" /usr/lib/systemd/system/caddy.service /lib/systemd/system/caddy.service 2>/dev/null' ||
	{ echo "caddy.service does not grant CAP_NET_BIND_SERVICE" >&2; exit 1; }
# DMS's own units that talk NFS (backups and the page's Test button) must
# connect from a reserved port, as a NAS expects.
for unit in dms-web dms-backup; do
	in_root grep -q "^AmbientCapabilities=CAP_NET_BIND_SERVICE" /etc/systemd/system/\$unit.service ||
		{ echo "\$unit.service does not grant CAP_NET_BIND_SERVICE (needed for NFS)" >&2; exit 1; }
done

# No secrets, nothing that must be unique per container, and no caches.
for f in etc/$APP/$APP.env etc/$APP/provisioned var/lib/$APP/$APP.db root/$APP-admin-password root/$APP-api-token \\
	var/lib/$APP/update-config/run-now var/lib/$APP/update-config/auto var/lib/$APP/update-status/status.json var/lib/$APP/update-status/.fresh \\
	var/lib/$APP/claude-api-key var/lib/$APP/tls-config/request var/lib/$APP/update-status/tls.json \\
	var/lib/$APP/smb-config/request var/lib/$APP/update-status/smb.json \\
	etc/caddy/dms/Caddyfile etc/caddy/dms/root.crt; do
	[ ! -e "\$root/\$f" ] || { echo "the image must not contain /\$f" >&2; exit 1; }
done
# Above all no certificate authority: every container creates its own at
# first boot. One baked into the image would be the same root, with the same
# key, in every container ever made from it. (Running caddy, even just
# "caddy validate", creates one: nothing in the build may do that.)
for d in var/lib/caddy/.local var/lib/caddy/.config root/.local/share/caddy root/.config/caddy; do
	[ ! -e "\$root/\$d" ] || { echo "the image contains Caddy data (/\$d): a certificate authority must never be built in" >&2; exit 1; }
done
if find "\$root/var/lib/caddy" "\$root/root" "\$root/etc/caddy" \\( -name '*.key' -o -name 'root.crt' -o -name 'intermediate.crt' \\) 2>/dev/null | grep -q .; then
	echo "the image contains certificate or key files under /var/lib/caddy, /root or /etc/caddy" >&2; exit 1
fi
# Samba's machine identity and passwords are made when smbd first runs in each container.
rm -f "\$root"/var/lib/samba/private/secrets.tdb "\$root"/var/lib/samba/private/passdb.tdb
rm -f "\$root"/etc/ssh/ssh_host_*
: >"\$root/etc/machine-id"
rm -f "\$root/var/lib/dbus/machine-id" "\$root/etc/hostname"
rm -rf "\$root"/var/lib/apt/lists/* "\$root"/var/cache/apt/*.bin "\$root"/var/cache/apt/archives/*.deb
find "\$root/var/log" -type f -exec truncate -s 0 {} +
rm -rf "\$root"/tmp/* "\$root"/var/tmp/* "\$root/root/.bash_history" "\$root/root/.cache" "\$root/var/lib/$APP/.cache"
find "\$root/var/lib/$APP/work" -mindepth 1 -delete
CUSTOMIZE
chmod +x "$work/customize.sh"

log "building $name ($APP $VERSION on Debian $OS_VERSION, $ARCH)"
mmdebstrap \
	--variant=apt \
	--architectures="$ARCH" \
	--include="$pkg_list" \
	--skip=output/dev \
	"${apt_opts[@]}" \
	--dpkgopt='path-exclude=/usr/share/man/*' \
	--dpkgopt='path-exclude=/usr/share/doc/*' \
	--dpkgopt='path-include=/usr/share/doc/*/copyright' \
	--dpkgopt='path-exclude=/usr/share/locale/*' \
	--dpkgopt='path-include=/usr/share/locale/locale.alias' \
	--customize-hook="$work/customize.sh \"\$1\"" \
	"$SUITE" "$output" "${sources[@]}"

log "template written: $output ($(du -h "$output" | cut -f1))"
here=$(cd "$(dirname "$0")" && pwd)
cat <<NEXT

Check it:    python3 $here/check-template.py $output --require usr/local/bin/dms
Use it:      copy to /var/lib/vz/template/cache/ on the Proxmox host, then
             Create CT > Template: $name  (unprivileged, nesting on)
             See docs/install-proxmox.md
NEXT
