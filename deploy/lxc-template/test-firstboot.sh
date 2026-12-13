#!/usr/bin/env bash
# Runs first boot inside a chroot of a built template and checks the result.
# Not a boot test (no systemd, no Proxmox), but it runs the image's own
# binaries as the image's own users.
#   sudo deploy/lxc-template/test-firstboot.sh dist/debian-13-dms_<version>_amd64.tar.zst
set -euo pipefail
template=${1:?usage: $0 TEMPLATE.tar.zst}
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }

work=$(mktemp -d)
root=$work/root
nas=$work/nas
started=0
cleanup() {
	if [ "$started" = 1 ]; then
		pkill -f "caddy run --config /etc/caddy/dms/Caddyfile" 2>/dev/null || true
		pkill -f "dms.cli web" 2>/dev/null || true
		sleep 1
	fi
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

# 0. The image carries no certificate authority.
[ -z "$(find "$root/var/lib/caddy" "$root/root" "$root/etc/caddy" \( -name '*.key' -o -name 'root.crt' -o -name 'intermediate.crt' \) 2>/dev/null)" ] ||
	fail "the image contains Caddy PKI files before first boot"
[ ! -e "$root/var/lib/caddy/.local" ] || fail "the image contains /var/lib/caddy/.local"
ok "no Caddy certificate authority in the image before first boot"

# The updater is installed, has asked for nothing yet, and knows its version.
[ -x "$root/usr/local/sbin/dms-update" ] || fail "no updater in the image"
grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+' "$root/opt/dms/VERSION" || fail "no /opt/dms/VERSION"
[ "$(cat "$root/etc/dms/update-repo")" = mastifdogo/DMS ] || fail "wrong /etc/dms/update-repo"
[ "$(stat -c '%a %u' "$root/etc/dms/update-repo")" = "644 0" ] || fail "update-repo must be root's and not writable by others"
[ -z "$(find "$root/var/lib/dms/update-config" "$root/var/lib/dms/update-status" -mindepth 1)" ] || fail "the image carries an update request or status"
[ "$(stat -c '%a %u:%g' "$root/var/lib/dms/update-config")" = "750 990:990" ] || fail "update-config is not the service user's"
[ "$(stat -c '%a %u:%g' "$root/var/lib/dms/update-status")" = "750 0:990" ] || fail "update-status must be writable by root only"
[ "$(stat -c '%a %u' "$root/var/cache/dms-update")" = "700 0" ] || fail "the update cache is not root-only"
[ "$(stat -c '%a %u:%g' "$root/var/lib/dms/tls-config")" = "750 990:990" ] || fail "tls-config is not the service user's"
[ -z "$(find "$root/var/lib/dms/tls-config" -mindepth 1)" ] || fail "the image carries a request for certificate names"
[ ! -e "$root/var/lib/dms/claude-api-key" ] || fail "the image carries a Claude API key"
for unit in dms-update.timer dms-update.path dms-tls.path; do
	[ -n "$(find "$root/etc/systemd/system" -type l -name "$unit")" ] || fail "$unit is not enabled"
done
if in_root runuser -u dms -- sh -c 'echo x >/var/lib/dms/update-status/status.json || echo x >/etc/dms/update-repo || echo x >/usr/local/sbin/dms-update' 2>/dev/null; then
	fail "the service user can write the updater's status, repository or program"
fi
ok "updater installed: version $(cat "$root/opt/dms/VERSION"), units enabled, nothing asked for in the image"

# 1. No NAS folder mounted: setup finishes, warns, and writes nothing to /data.
out=$(in_root /usr/local/sbin/dms-firstboot 2>&1) || fail "first boot failed without /data: $out"
grep -q "pct set <ctid> -mp0" <<<"$out" || fail "no host command in the warning: $out"
[ -z "$(ls -A "$root/data")" ] || fail "something was written to /data although it is not a mount"
[ -f "$root/etc/dms/provisioned" ] || fail "no state file"
[ "$(stat -c '%a %U:%G' "$root/etc/dms/dms.env")" = "640 root:dms" ] ||
	[ "$(stat -c '%a %u:%g' "$root/etc/dms/dms.env")" = "640 0:990" ] || fail "wrong mode or owner on dms.env"
grep -q '^ANTHROPIC_API_KEY=$' "$root/etc/dms/dms.env" || fail "ANTHROPIC_API_KEY is not empty"
grep -Eq '^DMS_SECRET_KEY=.{32,}$' "$root/etc/dms/dms.env" || fail "no secret key"
for f in root/dms-admin-password root/dms-api-token; do
	[ "$(stat -c '%a %u' "$root/$f")" = "600 0" ] || fail "/$f is not root-only"
done
[ "$(stat -c '%u' "$root/var/lib/dms/dms.db")" = 990 ] || fail "the database is not owned by dms"
ls "$root"/etc/ssh/ssh_host_*_key >/dev/null || fail "no SSH host keys"
grep -q "dms-admin-password" "$root/etc/motd" || fail "motd does not say where the login is"
ok "first boot without /data: warns, provisions, writes nothing to /data"
[ -e "$root/var/lib/dms/update-config/run-now" ] || fail "first boot did not ask the updater for the newest release"
[ "$(stat -c '%u' "$root/var/lib/dms/update-status/.fresh")" = 0 ] || fail "first boot did not leave the root-owned fresh mark"
[ "$(stat -c '%u' "$root/var/lib/dms/update-config/run-now")" = 990 ] || fail "run-now is not the service user's"
rm -f "$root/var/lib/dms/update-config/run-now"
in_root dms update --auto on >/dev/null && [ "$(cat "$root/var/lib/dms/update-config/auto")" = on ] || fail "dms update --auto on"
in_root dms update --auto off >/dev/null && [ ! -e "$root/var/lib/dms/update-config/auto" ] || fail "dms update --auto off"
ok "first boot asks the updater for the newest release; dms update --auto switches it"

# HTTPS: the CA exists now, made in this "container"; the Caddyfile is valid.
pki=$root/var/lib/caddy/.local/share/caddy/pki/authorities/local
for f in root.crt root.key intermediate.crt intermediate.key; do [ -s "$pki/$f" ] || fail "first boot did not create $f"; done
[ "$(stat -c '%a' "$pki/root.key")" = 600 ] || fail "root.key is not mode 600"
[ "$(in_root stat -c '%U' /var/lib/caddy/.local/share/caddy/pki/authorities/local/root.key)" = caddy ] || fail "root.key is not owned by caddy"
[ ! -e "$root/root/.local/share/caddy" ] || fail "a second CA was created under /root"
cmp -s "$pki/root.crt" "$root/etc/caddy/dms/root.crt" || fail "/etc/caddy/dms/root.crt is not the root"
in_root env HOME=/var/lib/caddy runuser -u caddy -- caddy validate --config /etc/caddy/dms/Caddyfile --adapter caddyfile >/dev/null 2>&1 ||
	fail "caddy validate fails on the generated Caddyfile"
fp=$(in_root openssl x509 -in /etc/caddy/dms/root.crt -noout -fingerprint -sha256 | cut -d= -f2)
[ "$(echo "$fp" | tr -cd ':' | wc -c)" = 31 ] || fail "no SHA-256 fingerprint for the root"
grep -qF "$fp" "$root/etc/motd" || fail "the fingerprint is not in /etc/motd"
grep -qF "$fp" "$root/etc/issue" || fail "the fingerprint is not in /etc/issue"
names=$(sed -n 's/^TLS_NAMES=//p' "$root/etc/dms/dms.env")
[ -n "$names" ] || fail "TLS_NAMES was not filled in"
first=${names%%,*}
grep -q "default_sni $first" "$root/etc/caddy/dms/Caddyfile" || fail "default_sni is not the first name"
if grep -q '^DMS_HOST=' "$root/etc/dms/dms.env"; then fail "the env file still has DMS_HOST"; fi
ok "first boot created the CA (root $fp), TLS_NAMES=$names, and a Caddyfile that validates"
in_root dms tls add-name extra-name.lan >/dev/null || fail "tls add-name"
grep -q "extra-name.lan" "$root/etc/caddy/dms/Caddyfile" || fail "add-name did not reach the Caddyfile"
if in_root dms tls add-name 'http://bad' >/dev/null 2>&1; then fail "a bad name was accepted"; fi
in_root dms tls remove-name extra-name.lan >/dev/null || fail "tls remove-name"
[ "$(sed -n 's/^TLS_NAMES=//p' "$root/etc/dms/dms.env")" = "$names" ] || fail "names differ after add and remove"
[ "$(stat -c '%a %u:%g' "$root/etc/dms/dms.env")" = "640 0:990" ] || fail "dms.env changed mode or owner"
ok "dms tls add-name / remove-name rewrite and validate the Caddyfile"
# The Settings page: the service user only asks; root checks and applies.
in_root runuser -u dms -- sh -c 'printf "add from-settings.lan\nadd http://bad\n" >/var/lib/dms/tls-config/request' || fail "the service user cannot ask for a name"
in_root dms tls apply-requests >/dev/null 2>&1 || fail "tls apply-requests"
grep -q "from-settings.lan" "$root/etc/caddy/dms/Caddyfile" || fail "a name asked for from Settings did not reach the Caddyfile"
if grep -q "bad" "$root/etc/caddy/dms/Caddyfile"; then fail "a bad name asked for from Settings was accepted"; fi
[ ! -e "$root/var/lib/dms/tls-config/request" ] || fail "the request was not removed"
[ "$(stat -c '%a %u:%g' "$root/var/lib/dms/update-status/tls.json")" = "640 0:990" ] || fail "tls.json has the wrong owner or mode"
in_root runuser -u dms -- sh -c 'printf "remove from-settings.lan\n" >/var/lib/dms/tls-config/request'
in_root dms tls apply-requests >/dev/null 2>&1 || fail "tls apply-requests (remove)"
[ "$(sed -n 's/^TLS_NAMES=//p' "$root/etc/dms/dms.env")" = "$names" ] || fail "names differ after add and remove from Settings"
if in_root runuser -u dms -- sh -c 'echo x >/var/lib/dms/update-status/tls.json || echo x >>/etc/caddy/dms/Caddyfile' 2>/dev/null; then
	fail "the service user can write the names result or the Caddyfile"
fi
# A Claude API key saved on the Settings page: one private file, picked up without a restart.
in_root runuser -u dms -- /opt/dms/venv/bin/python -c 'from dms import claude_key, config; claude_key.save("sk-ant-test-" + "k" * 40); s = config.get_settings(); assert s.api_key_source == "settings", s.api_key_source' || fail "saving a Claude API key"
[ "$(stat -c '%a %u:%g' "$root/var/lib/dms/claude-api-key")" = "600 990:990" ] || fail "the saved key is not private to the service user"
rm -f "$root/var/lib/dms/claude-api-key" "$root/var/lib/dms/update-status/tls.json"
ok "Settings: names are asked for by the app and applied by root; a saved Claude key is a private file"
in_root /usr/local/sbin/dms-firstboot | grep -q "already provisioned" || fail "second run did not stop at the state file"
if in_root /usr/local/bin/dms doctor >"$work/doctor" 2>&1; then fail "doctor passed although /data is not mounted"; fi
grep -q "FAIL.*/data is a mount" "$work/doctor" || fail "doctor did not report the missing mount"
ok "second run is a no-op; doctor reports the missing mount"

# 2. The NAS folder arrives, owned by the service user: a document goes through.
chown 990:990 "$nas"
mount --bind "$nas" "$root/data"
in_root /usr/local/bin/dms doctor >"$work/doctor" 2>&1 || true
if grep "FAIL" "$work/doctor" | grep -qv "https on port 443"; then cat "$work/doctor"; fail "doctor fails with /data mounted and writable"; fi
ok "doctor: nothing wrong once /data is mounted and writable (Caddy is not running yet)"
in_root runuser -u dms -- sh -c 'cd /tmp && dms selftest' >/dev/null || fail "selftest"
in_root /usr/local/bin/dms worker --once >/dev/null || fail "worker --once"
in_root runuser -u dms -- /opt/dms/venv/bin/python -c '
from PIL import Image, ImageDraw, ImageFont
image = Image.new("RGB", (1700, 400), "white")
ImageDraw.Draw(image).text((80, 120), "Water bill reference 77120", fill="black", font=ImageFont.load_default(size=56))
image.save("/data/consume/bill.png", dpi=(300, 300))'
# The worker takes a file only once it has stopped changing, so poll a few times.
found=0
for _ in $(seq 1 20); do
	in_root /usr/local/bin/dms worker --once >/dev/null || fail "worker --once with a document"
	found=$(in_root runuser -u dms -- sqlite3 /var/lib/dms/dms.db "SELECT COUNT(*) FROM documents_fts WHERE documents_fts MATCH '77120'")
	[ "$found" = 1 ] && break
	sleep 3
done
[ "$found" = 1 ] || fail "the test document was not indexed (found=$found)"
[ -n "$(find "$nas/originals" -name bill.png)" ] || fail "the original is not in /data/originals"
[ -n "$(find "$nas/archive" -name '*.pdf')" ] || fail "no searchable PDF in /data/archive"
ok "a document dropped in /data/consume is OCRed, indexed and filed"
side=$(find "$nas/originals" -name 'bill.png.dms.json' | head -n1)
[ -n "$side" ] || fail "no sidecar file next to the original"
grep -q '"dms_sidecar": 1' "$side" && grep -q "77120" "$side" || fail "the sidecar does not hold the document's text"
[ "$(stat -c '%u' "$side")" = 990 ] || fail "the sidecar is not the service user's"
in_root /usr/local/bin/dms sidecars restore --dry-run | grep -q "1 already up to date" || fail "sidecars restore --dry-run"
ok "its details and text are in a sidecar file next to the original on the NAS"

# 3. Through Caddy, run the way its unit runs it: as the caddy user, with the
#    one capability that lets it open ports 80 and 443.
if (exec 3<>/dev/tcp/127.0.0.1/80) 2>/dev/null || (exec 3<>/dev/tcp/127.0.0.1/443) 2>/dev/null || (exec 3<>/dev/tcp/127.0.0.1/8080) 2>/dev/null; then
	echo "  skip  ports 80, 443 or 8080 are in use on this machine: the live HTTPS checks were NOT run"
else
	started=1
	clean="env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8"
	(cd / && chroot "$root" runuser -u dms -- $clean HOME=/var/lib/dms /usr/local/bin/dms web >"$work/web.log" 2>&1 &)
	(cd / && chroot "$root" $clean HOME=/var/lib/caddy setpriv --reuid caddy --regid caddy --init-groups \
		--inh-caps=-all,+net_bind_service --ambient-caps=-all,+net_bind_service --bounding-set=-all,+net_bind_service \
		caddy run --config /etc/caddy/dms/Caddyfile >"$work/caddy.log" 2>&1 &)
	token=$(cat "$root/root/dms-api-token")
	ca=$root/etc/caddy/dms/root.crt
	# No proxy and no certificate settings from this machine's environment.
	call() { env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u CURL_CA_BUNDLE -u SSL_CERT_FILE NO_PROXY='*' curl -sS --max-time 20 "$@"; }
	up=0
	for _ in $(seq 1 30); do
		# -f: wait for the app behind Caddy too, not only for Caddy (which answers 502 until then).
		if call -f --cacert "$ca" --resolve "$first:443:127.0.0.1" -o /dev/null "https://$first/healthz" 2>/dev/null; then up=1; break; fi
		sleep 1
	done
	[ "$up" = 1 ] || { tail -5 "$work/caddy.log" >&2; fail "Caddy did not come up on 443 as the caddy user"; }
	ok "Caddy opened ports 80 and 443 as the caddy user with only CAP_NET_BIND_SERVICE"
	IFS=, read -ra all <<<"$names"
	for name in "${all[@]}"; do
		# An address is connected to as itself (it is this machine's): with no
		# name in the handshake, Caddy picks the certificate by the address reached.
		case "$name" in *[!0-9.]*) to=(--resolve "$name:443:127.0.0.1") ;; *) to=() ;; esac
		code=$(call --cacert "$ca" "${to[@]}" -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $token" "https://$name/api/v1/status") ||
			fail "https://$name/api/v1/status does not verify against the root"
		[ "$code" = 200 ] || fail "https://$name/api/v1/status answered $code"
	done
	ok "the API answers over https, verified against the root, for each of: $names"
	if call --resolve "$first:443:127.0.0.1" -o /dev/null "https://$first/healthz" 2>/dev/null; then fail "curl without the root accepted the certificate"; fi
	ok "without the root, verification fails"
	status=$(call --cacert "$ca" --resolve "$first:443:127.0.0.1" -H "Authorization: Bearer $token" "https://$first/api/v1/status")
	grep -qF "\"root_sha256\":\"$fp\"" <<<"$status" || fail "/status does not report the root's fingerprint: $status"
	grep -q '"leaf_expires":"20' <<<"$status" || fail "/status has no leaf_expires: $status"
	call -o "$work/ca.crt" -D "$work/ca.head" "http://127.0.0.1/ca.crt"
	cmp -s "$work/ca.crt" "$ca" || fail "http /ca.crt is not the root certificate"
	grep -qi '^content-type: application/x-pem-file' "$work/ca.head" || fail "/ca.crt has the wrong content type"
	[ "$(call -o /dev/null -w '%{http_code} %{redirect_url}' "http://127.0.0.1/api/v1/status")" = "308 https://127.0.0.1/api/v1/status" ] ||
		fail "http does not redirect to https"
	ok "http serves only /ca.crt (the root, as PEM) and redirects everything else"
	hsts=$(call --cacert "$ca" --resolve "$first:443:127.0.0.1" -D - -o /dev/null "https://$first/login" | tr -d '\r' | grep -i '^strict-transport-security:' || true)
	grep -qiE '^strict-transport-security: max-age=[0-9]+$' <<<"$hsts" || fail "no HSTS header, or one with preload/includeSubDomains: '$hsts'"
	ok "HSTS is sent, without preload or includeSubDomains"
	address=$(hostname -I 2>/dev/null | awk '{print $1}')
	if [ -n "$address" ]; then
		if (exec 3<>"/dev/tcp/$address/8080") 2>/dev/null; then fail "the app answers on $address:8080; it must be on 127.0.0.1 only"; fi
		ok "port 8080 is closed on $address; open on 127.0.0.1 only"
	fi
	in_root /usr/local/bin/dms doctor >"$work/doctor" 2>&1 || { cat "$work/doctor"; fail "doctor fails with everything running"; }
	grep -q "ok.*certificate valid until" "$work/doctor" || fail "doctor did not check the served certificate"
	ok "doctor passes with Caddy running (certificate dates, key permissions, port 8080)"
	pkill -f "caddy run --config /etc/caddy/dms/Caddyfile" || true
	pkill -f "dms.cli web" || true
	started=0
fi

# Backups go only to an NFS export set on the page: a new container has none,
# so a backup refuses (exit 3, which the updater turns into "set one up")
# and writes nothing on the NAS folder.
code=0
in_root /usr/local/bin/dms backup >"$work/backup" 2>&1 || code=$?
[ "$code" = 3 ] || { cat "$work/backup"; fail "backup without an export: exit $code, not 3"; }
grep -q "set up an NFS export under Settings" "$work/backup" || fail "backup without an export does not say to set one up"
[ ! -e "$nas/backups" ] || fail "something wrote /data/backups"
ok "backup without an NFS export refuses and says where to set one"
echo "first-boot test passed (not a boot test: systemd and Proxmox are not involved)"
