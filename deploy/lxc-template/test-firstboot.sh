#!/usr/bin/env bash
# Runs first boot inside a chroot of a built template and checks the result.
# Not a boot test (no systemd, no Proxmox), but it runs the image's own
# binaries as the image's own users.
#   sudo deploy/lxc-template/test-firstboot.sh dist/debian-13-docwiki_<version>_amd64.tar.zst
set -euo pipefail
template=${1:?usage: $0 TEMPLATE.tar.zst}
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }

work=$(mktemp -d)
root=$work/root
nas=$work/nas
cleanup() {
	pkill -f "$root" 2>/dev/null || true
	for m in "$root/data" "$root/proc" "$root/dev"; do umount "$m" 2>/dev/null || true; done
	rm -rf "$work"
}
trap cleanup EXIT
fail() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "  ok    $*"; }
in_root() { chroot "$root" env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LANG=C.UTF-8 "$@"; }

mkdir -p "$root" "$nas"
zstd -dc "$template" | python3 -c '
import sys, tarfile
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as t:
    t.extractall(sys.argv[1], filter="fully_trusted")' "$root"
mount -t proc proc "$root/proc"
mount --bind /dev "$root/dev"

# 1. No NAS folder mounted: setup finishes, warns, and writes nothing to /data.
out=$(in_root /usr/local/sbin/docwiki-firstboot 2>&1) || fail "first boot failed without /data: $out"
grep -q "pct set <ctid> -mp0" <<<"$out" || fail "no host command in the warning: $out"
[ -z "$(ls -A "$root/data")" ] || fail "something was written to /data although it is not a mount"
[ -f "$root/etc/docwiki/provisioned" ] || fail "no state file"
[ "$(stat -c '%a %U:%G' "$root/etc/docwiki/docwiki.env")" = "640 root:docwiki" ] ||
	[ "$(stat -c '%a %u:%g' "$root/etc/docwiki/docwiki.env")" = "640 0:990" ] || fail "wrong mode or owner on docwiki.env"
grep -q '^ANTHROPIC_API_KEY=$' "$root/etc/docwiki/docwiki.env" || fail "ANTHROPIC_API_KEY is not empty"
grep -Eq '^DOCWIKI_SECRET_KEY=.{32,}$' "$root/etc/docwiki/docwiki.env" || fail "no secret key"
for f in root/docwiki-admin-password root/docwiki-api-token; do
	[ "$(stat -c '%a %u' "$root/$f")" = "600 0" ] || fail "/$f is not root-only"
done
[ "$(stat -c '%u' "$root/var/lib/docwiki/docwiki.db")" = 990 ] || fail "the database is not owned by docwiki"
ls "$root"/etc/ssh/ssh_host_*_key >/dev/null || fail "no SSH host keys"
grep -q "docwiki-admin-password" "$root/etc/motd" || fail "motd does not say where the login is"
ok "first boot without /data: warns, provisions, writes nothing to /data"
in_root /usr/local/sbin/docwiki-firstboot | grep -q "already provisioned" || fail "second run did not stop at the state file"
if in_root /usr/local/bin/docwiki doctor >"$work/doctor" 2>&1; then fail "doctor passed although /data is not mounted"; fi
grep -q "FAIL.*/data is a mount" "$work/doctor" || fail "doctor did not report the missing mount"
ok "second run is a no-op; doctor reports the missing mount"

# 2. The NAS folder arrives, owned by the service user: a document goes through.
chown 990:990 "$nas"
mount --bind "$nas" "$root/data"
in_root /usr/local/bin/docwiki doctor >"$work/doctor" 2>&1 || { cat "$work/doctor"; fail "doctor fails with /data mounted and writable"; }
ok "doctor passes once /data is mounted and writable"
in_root runuser -u docwiki -- sh -c 'cd /tmp && docwiki selftest' >/dev/null || fail "selftest"
in_root /usr/local/bin/docwiki worker --once >/dev/null || fail "worker --once"
in_root runuser -u docwiki -- /opt/docwiki/venv/bin/python -c '
from PIL import Image, ImageDraw, ImageFont
image = Image.new("RGB", (1700, 400), "white")
ImageDraw.Draw(image).text((80, 120), "Water bill reference 77120", fill="black", font=ImageFont.load_default(size=56))
image.save("/data/consume/bill.png", dpi=(300, 300))'
# The worker takes a file only once it has stopped changing, so poll a few times.
found=0
for _ in $(seq 1 20); do
	in_root /usr/local/bin/docwiki worker --once >/dev/null || fail "worker --once with a document"
	found=$(in_root runuser -u docwiki -- sqlite3 /var/lib/docwiki/docwiki.db "SELECT COUNT(*) FROM documents_fts WHERE documents_fts MATCH '77120'")
	[ "$found" = 1 ] && break
	sleep 3
done
[ "$found" = 1 ] || fail "the test document was not indexed (found=$found)"
[ -n "$(find "$nas/originals" -name bill.png)" ] || fail "the original is not in /data/originals"
[ -n "$(find "$nas/archive" -name '*.pdf')" ] || fail "no searchable PDF in /data/archive"
ok "a document dropped in /data/consume is OCRed, indexed and filed"
in_root /usr/local/bin/docwiki backup >/dev/null || fail "backup"
ls "$nas"/backups/docwiki-*.db >/dev/null || fail "no backup file"
ok "backup written to /data/backups"
echo "first-boot test passed (not a boot test: systemd and Proxmox are not involved)"
