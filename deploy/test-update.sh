#!/usr/bin/env bash
# Tests deploy/dms-update.sh without a container: a copy of it with its
# paths pointed at a scratch folder, a pretend github.com on localhost serving
# a release built from this checkout, pretend systemctl and chgrp, and the
# install step replaced by "write the release's version to VERSION". Needs no
# root and no network.
#   deploy/test-update.sh
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
s=$(mktemp -d)
pids=()
cleanup() { for p in "${pids[@]:-}"; do [ -n "$p" ] && kill "$p" 2>/dev/null || true; done; rm -rf "$s"; }
trap cleanup EXIT
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy CURL_CA_BUNDLE
export NO_PROXY='*' no_proxy='*'
fail() { echo "FAIL: $*" >&2; [ -f "$s/out" ] && sed 's/^/    /' "$s/out" >&2; exit 1; }
ok() { echo "  ok    $*"; }

new=v99.0.0
mkdir -p "$s"/{etc,config,status,cache,lib,bin,fake,site/o/r/releases/download/$new,build}
echo o/r >"$s/etc/update-repo"
echo v0.0.1 >"$s/lib/VERSION"
echo old >"$s/lib/marker"
echo wrapper >"$s/bin/dms"

# The release the pretend GitHub offers: this checkout, as make-release.sh packs it.
cp -R "$here"/{dms,prompts,deploy,docs,README.md,pyproject.toml,requirements.lock,requirements.in} "$s/build/"
(cd "$s/build" && sh deploy/make-release.sh $new >/dev/null)
rel=$s/site/o/r/releases/download/$new
cp "$s/build/dist/dms-$new-linux-amd64.tar.gz" "$rel/"
(cd "$rel" && sha256sum dms-$new-linux-amd64.tar.gz >SHA256SUMS)
echo "$new" >"$s/site/latest-tag"

port() { python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'; }
gh_port=$(port)
health_port=$(port)
cat >"$s/server.py" <<'PY'
import http.server, json, pathlib, sys
site = pathlib.Path(sys.argv[2])
GOOD = "Bearer github_pat_" + "a" * 30
class H(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k): super().__init__(*a, directory=str(site), **k)
    def log_message(self, *a): pass
    def send(self, code, body=b"", ctype="application/json", location=None):
        self.send_response(code)
        if location: self.send_header("Location", location)
        self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body))); self.end_headers()
        if self.command == "GET": self.wfile.write(body)
        return True
    def api(self):
        # A pretend api.github.com: answers only a request with the good token,
        # 401 for any other token, 404 (as for a private repository) without one.
        auth = self.headers.get("Authorization", "")
        if auth != GOOD: return self.send(401 if auth else 404)
        tag = (site / "latest-tag").read_text().strip()
        rel = site / "o/r/releases/download" / tag
        names = sorted(p.name for p in rel.iterdir()) if rel.is_dir() else []
        if self.path == "/api/repos/o/r/releases/latest":
            assets = [{"id": i + 1, "name": n, "url": f"/api/repos/o/r/releases/assets/{i + 1}"} for i, n in enumerate(names)]
            return self.send(200, json.dumps({"tag_name": tag, "assets": assets}).encode())
        if self.path.startswith("/api/repos/o/r/releases/assets/") and self.headers.get("Accept") == "application/octet-stream":
            i = int(self.path.rsplit("/", 1)[1]) - 1
            if 0 <= i < len(names):
                # GitHub sends a download to a signed address on another host.
                return self.send(302, location=f"http://localhost:{sys.argv[1]}/objects/{tag}/{names[i]}")
        return self.send(404)
    def answer(self):
        if self.path.startswith("/api/"): return self.api()
        if self.path.startswith("/objects/"):
            if self.headers.get("Authorization"): (site / "leaked").write_text(self.path)
            self.path = "/o/r/releases/download/" + self.path[len("/objects/"):]
            return False
        if (site / "private").exists() and self.path.startswith("/o/r/"): return self.send(404)
        if self.path.endswith("/releases/latest"):
            tag = (site / "latest-tag").read_text().strip()
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{sys.argv[1]}{self.path[:-len('latest')]}tag/{tag}")
            self.end_headers()
            return True
        if self.path == "/healthz":
            self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers()
            if self.command == "GET": self.wfile.write(b"ok")
            return True
        return False
    def do_HEAD(self):
        if not self.answer(): super().do_HEAD()
    def do_GET(self):
        if not self.answer(): super().do_GET()
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
PY
serve() { python3 "$s/server.py" "$1" "$s/site" & pids+=($!); }
wait_for() { for _ in $(seq 50); do curl -fs -o /dev/null "$1" && return 0; sleep 0.1; done; fail "no answer from $1"; }
serve "$gh_port"
serve "$health_port"; health_pid=$!
wait_for "http://127.0.0.1:$gh_port/latest-tag"
wait_for "http://127.0.0.1:$health_port/healthz"

# Pretend system commands. systemctl records what it was asked.
cat >"$s/fake/systemctl" <<FAKE
#!/bin/sh
echo "\$*" >>"$s/systemctl.log"
[ "\$1 \$2" = "start dms-backup.service" ] && { [ -e "$s/backup-fails" ] || [ -e "$s/backup-not-set" ]; } && exit 1
[ "\$1" = show ] && [ -e "$s/backup-not-set" ] && { echo 3; exit 0; }
[ "\$1" = show ] && { echo 1; exit 0; }
exit 0
FAKE
printf '#!/bin/sh\nexit 0\n' >"$s/fake/chgrp"
cat >"$s/fake-install.sh" <<FAKE
#!/bin/sh
# Stands in for deploy/install.sh, and is run from the unpacked release.
[ "\$INSTALL_PACKAGES" = auto ] || exit 1
[ "\$DMS_UPDATE_REPO" = o/r ] || exit 1
[ -e "$s/install-fails" ] && exit 1
echo "v\$(sed -n 's/^__version__ = "\\(.*\\)"\$/\\1/p' dms/__init__.py)" >"$s/lib/VERSION"
echo new >"$s/lib/marker"
FAKE
chmod +x "$s/fake/systemctl" "$s/fake/chgrp"

sed -e "s#^REPO_FILE=.*#REPO_FILE=$s/etc/update-repo#" -e "s#^CONFIG_DIR=.*#CONFIG_DIR=$s/config#" \
	-e "s#^TOKEN_FILE=.*#TOKEN_FILE=$s/etc/github-token#" -e "s#^STATUS_DIR=.*#STATUS_DIR=$s/status#" -e "s#^CACHE_DIR=.*#CACHE_DIR=$s/cache#" \
	-e "s#^LIB=.*#LIB=$s/lib#" -e "s#^BIN=.*#BIN=$s/bin/dms#" -e "s#^ARCH=.*#ARCH=amd64#" \
	-e "s#^HEALTH_URL=.*#HEALTH_URL=http://127.0.0.1:$health_port/healthz#" \
	-e "s#sh deploy/install.sh#sh $s/fake-install.sh#" \
	-e 's#while \[ \$i -lt 30 \]#while [ $i -lt 2 ]#' -e 's#^\t\tsleep 2$#\t\tsleep 0.2#' \
	"$here/deploy/dms-update.sh" >"$s/update.sh"
for want in "TOKEN_FILE=$s" "REPO_FILE=$s" "CONFIG_DIR=$s" "STATUS_DIR=$s" "CACHE_DIR=$s" "LIB=$s" "BIN=$s" "$s/fake-install.sh" "lt 2 ]" "sleep 0.2"; do
	grep -qF -- "$want" "$s/update.sh" || fail "the test could not point the updater at its scratch folder ($want)"
done
if grep -n '/var/lib/dms\|/opt/dms\|/etc/dms\|/usr/local' "$s/update.sh" | grep -v '^[0-9]*:#'; then fail "the copy still names a system path"; fi

run() { # sets $code; output in $s/out
	code=0
	PATH="$s/fake:$PATH" DMS_UPDATE_GITHUB="http://127.0.0.1:$gh_port" DMS_UPDATE_API="http://127.0.0.1:$gh_port/api" \
		sh "$s/update.sh" >"$s/out" 2>&1 || code=$?
}
state() { python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$s/status/status.json" "$1"; }
reset() { echo v0.0.1 >"$s/lib/VERSION"; echo old >"$s/lib/marker"; : >"$s/systemctl.log"; rm -f "$s/status/status.json"; }
: >"$s/systemctl.log"

# 1. Nothing asked: nothing happens.
run
[ "$code" = 0 ] && [ ! -e "$s/status/status.json" ] && [ ! -s "$s/systemctl.log" ] || fail "did something without being asked"
ok "no request: does nothing"

# 2. "auto" with anything but the word "on": nothing happens.
for word in yes ON "on; rm -rf /" onward; do
	printf '%s' "$word" >"$s/config/auto"
	run
	[ "$code" = 0 ] && [ ! -e "$s/status/status.json" ] || fail "auto='$word' started an update"
done
rm -f "$s/config/auto"
ok "auto set to anything but 'on': does nothing"

# 3. run-now: installs the newest release, after a backup, and deletes the request.
touch "$s/config/run-now"
run
[ "$code" = 0 ] || fail "run-now failed"
[ ! -e "$s/config/run-now" ] || fail "the request file was not deleted"
[ "$(cat "$s/lib/VERSION")" = "$new" ] && [ "$(cat "$s/lib/marker")" = new ] || fail "the release was not installed"
[ "$(state state)" = ok ] && [ "$(state installed)" = "$new" ] && [ "$(state current)" = v0.0.1 ] || fail "wrong status.json: $(cat "$s/status/status.json")"
[ "$(sed -n 1p "$s/systemctl.log")" = "start dms-backup.service" ] || fail "the backup did not run first"
grep -qx "restart dms-web.service dms-worker.service" "$s/systemctl.log" || fail "the services were not restarted"
[ "$(cat "$s/cache/previous-lib/VERSION")" = v0.0.1 ] || fail "no copy of the previous version was kept"
[ -z "$(ls "$s/cache" | grep '^v' || true)" ] || fail "the download was left in the cache"
ok "run-now: backs up, installs $new, restarts, deletes the request"

# 4. Again: up to date, nothing restarted.
: >"$s/systemctl.log"
touch "$s/config/run-now"
run
[ "$code" = 0 ] && [ "$(state state)" = ok ] && grep -q "Up to date" "$s/status/status.json" || fail "second run did not say up to date"
[ ! -s "$s/systemctl.log" ] || fail "an up-to-date check touched the services"
ok "second run: up to date, touches nothing"

# 5. An older "latest" is not installed (no downgrade).
echo v99.5.0 >"$s/lib/VERSION"
touch "$s/config/run-now"
run
[ "$code" = 0 ] && [ "$(cat "$s/lib/VERSION")" = v99.5.0 ] && grep -q "Up to date" "$s/status/status.json" || fail "downgraded to an older release"
ok "an older release is never installed"

# 6. The backup fails: nothing is installed.
reset
touch "$s/backup-fails" "$s/config/run-now"
run
[ "$code" != 0 ] && [ "$(state state)" = error ] && [ "$(cat "$s/lib/marker")" = old ] || fail "installed although the backup failed"
grep -q "restart" "$s/systemctl.log" && fail "restarted although the backup failed"
[ ! -e "$s/config/run-now" ] || fail "a failed update left its request (it would be retried in a loop)"
grep -q "NFS export failed" "$s/status/status.json" || fail "a failed backup was not reported as one"
rm -f "$s/backup-fails"
ok "backup fails: nothing installed, request not left behind"

# 6a. No backup export set at all: nothing installed, and the page says where to set one.
reset
touch "$s/backup-not-set" "$s/config/run-now"
run
[ "$code" != 0 ] && [ "$(cat "$s/lib/marker")" = old ] || fail "installed although no backup export is set"
grep -q "set up an NFS export under Settings" "$s/status/status.json" || fail "the status does not say to set up an export"
rm -f "$s/backup-not-set"
ok "no backup export: nothing installed, and the status says to set one up"

# 6b. First boot's mark: installs without a backup, once.
reset
touch "$s/backup-fails" "$s/status/.fresh" "$s/config/run-now"
run
[ "$code" = 0 ] && [ "$(cat "$s/lib/VERSION")" = "$new" ] || fail "a fresh container could not update without a backup"
grep -q "dms-backup" "$s/systemctl.log" && fail "a fresh container's update ran the backup"
[ ! -e "$s/status/.fresh" ] || fail "the fresh mark was not removed"
reset
touch "$s/config/run-now"
run
[ "$code" != 0 ] && [ "$(cat "$s/lib/marker")" = old ] || fail "the fresh mark counted twice"
rm -f "$s/backup-fails"
ok "first boot's mark: one update without a backup, then backups again"

# 7. The installer fails: the old version is put back.
reset
touch "$s/install-fails" "$s/config/run-now"
run
[ "$code" != 0 ] && [ "$(state state)" = error ] && [ "$(cat "$s/lib/VERSION")" = v0.0.1 ] && [ "$(cat "$s/lib/marker")" = old ] || fail "no rollback after a failed install"
rm -f "$s/install-fails"
ok "installer fails: previous version put back"

# 8. The new version does not answer: the old version is put back.
reset
kill "$health_pid"; wait "$health_pid" 2>/dev/null || true
touch "$s/config/run-now"
run
[ "$code" != 0 ] && [ "$(state state)" = error ] || fail "an update that does not start was reported as fine"
[ "$(cat "$s/lib/VERSION")" = v0.0.1 ] && [ "$(cat "$s/lib/marker")" = old ] || fail "no rollback when the new version does not start"
grep -q "v0.0.1 was put back" "$s/status/status.json" || fail "the status does not say the old version is back"
[ "$(grep -c '^restart' "$s/systemctl.log")" = 2 ] || fail "expected a restart for the new and one for the old version"
serve "$health_port"; health_pid=$!
wait_for "http://127.0.0.1:$health_port/healthz"
ok "new version does not start: previous version put back and restarted"

# 9. A download that does not match SHA256SUMS is refused before anything runs.
reset
cp "$rel/SHA256SUMS" "$s/sums"
sed -i 's/^[0-9a-f]\{8\}/00000000/' "$rel/SHA256SUMS"
touch "$s/config/run-now"
run
[ "$code" != 0 ] && grep -q "checksum mismatch" "$s/status/status.json" && [ "$(cat "$s/lib/marker")" = old ] || fail "a bad checksum was accepted"
[ ! -s "$s/systemctl.log" ] || fail "a bad download got as far as the backup or a restart"
[ -z "$(ls "$s/cache" | grep '^v' || true)" ] || fail "the bad download was left in the cache"
cp "$s/sums" "$rel/SHA256SUMS"
ok "bad checksum: refused, nothing run, download removed"

# 10. A tag that is not a version is refused.
for tag in 'v1.0' 'latest' 'v1.2.3/../../x' 'v1.2.3;id'; do
	reset
	echo "$tag" >"$s/site/latest-tag"
	touch "$s/config/run-now"
	run
	[ "$code" != 0 ] && [ "$(state state)" = error ] && [ "$(cat "$s/lib/marker")" = old ] || fail "tag '$tag' was accepted"
done
echo "$new" >"$s/site/latest-tag"
ok "a tag that is not vX.Y.Z is refused"

# 11. An invalid repository is refused before any request is made.
for repo in '' 'justone' 'o/r/extra' '../../etc' 'o/r;id' 'o/r x'; do
	reset
	echo "$repo" >"$s/etc/update-repo"
	touch "$s/config/run-now"
	run
	[ "$code" != 0 ] && grep -q "no valid repository" "$s/status/status.json" && [ "$(cat "$s/lib/marker")" = old ] || fail "repository '$repo' was accepted"
done
echo o/r >"$s/etc/update-repo"
ok "an invalid repository is refused"

# 12. GitHub cannot be reached: a plain error, nothing changed.
reset
touch "$s/config/run-now"
code=0
PATH="$s/fake:$PATH" DMS_UPDATE_GITHUB="http://127.0.0.1:1" sh "$s/update.sh" >"$s/out" 2>&1 || code=$?
[ "$code" != 0 ] && grep -q "could not be reached" "$s/status/status.json" && [ "$(cat "$s/lib/marker")" = old ] || fail "no clear error when GitHub is unreachable"
ok "GitHub unreachable: says so, changes nothing"

# 13. Automatic: runs when on, and then not again within 20 hours.
reset
printf on >"$s/config/auto"
run
[ "$code" = 0 ] && [ "$(cat "$s/lib/VERSION")" = "$new" ] || fail "automatic update did not install"
reset
run
[ "$code" = 0 ] && [ ! -e "$s/status/status.json" ] && [ "$(cat "$s/lib/VERSION")" = v0.0.1 ] || fail "a second automatic check ran within 20 hours"
touch -d '21 hours ago' "$s/status/.last-automatic"
run
[ "$code" = 0 ] && [ "$(cat "$s/lib/VERSION")" = "$new" ] || fail "automatic update did not run again after 21 hours"
ok "automatic: installs when 'on', at most once in 20 hours"

# 14. status.json is valid JSON whatever a message contains, and not world-readable.
[ "$(stat -c '%a' "$s/status/status.json")" = 640 ] || fail "status.json is not mode 640"
ok "status.json is mode 640"
# 15. A private repository without a token: says to save one, changes nothing.
reset
rm -f "$s/config/auto"
touch "$s/site/private" "$s/config/run-now"
run
[ "$code" != 0 ] && grep -q "private" "$s/status/status.json" && grep -q "Updates page" "$s/status/status.json" && [ "$(cat "$s/lib/marker")" = old ] ||
	fail "a private repository without a token did not ask for one"
[ "$(state token)" = none ] || fail "status.json does not say no token is saved"
ok "private repository, no token: asks for one on the Updates page"

# 16. Something that is not a token is not kept.
for junk in "not a token" "short_1" "github_pat_aaaaaaaaaaaaaaaaaaaaaaa;id"; do
	reset
	printf '%s\n' "$junk" >"$s/config/github-token"
	run
	[ ! -e "$s/config/github-token" ] && [ ! -e "$s/etc/github-token" ] || fail "'$junk' was kept as a token"
	grep -q "was not saved" "$s/status/status.json" || fail "the status does not say '$junk' was not saved"
done
ok "a string that is not a token: not kept, and the status says so"

# 17. A request file that is a link is not read (it could point at a root-only file).
reset
ln -s "$s/etc/update-repo" "$s/config/github-token"
run
[ ! -e "$s/config/github-token" ] && [ ! -L "$s/config/github-token" ] && [ ! -e "$s/etc/github-token" ] || fail "a symlinked request was followed"
ok "a request that is a symlink: removed, not read"

# 18. A token saved on the page: moved into the root-only file, and used to install through the API.
reset
good="github_pat_$(printf 'a%.0s' $(seq 30))"
printf '%s\n' "$good" >"$s/config/github-token"
run
[ "$code" = 0 ] || fail "the update with a token failed"
[ ! -e "$s/config/github-token" ] || fail "the token request was not deleted"
[ "$(cat "$s/etc/github-token")" = "$good" ] && [ "$(stat -c '%a' "$s/etc/github-token")" = 600 ] || fail "the token was not saved root-only"
[ "$(cat "$s/lib/VERSION")" = "$new" ] && [ "$(state token)" = saved ] || fail "a private repository did not install with the token"
grep -q "GitHub token saved" "$s/status/status.json" || fail "the status does not say the token was saved"
[ ! -e "$s/cache/.auth" ] || fail "the header file with the token was left behind"
[ ! -e "$s/site/leaked" ] || fail "the token was sent on to the download host"
grep -rqF "$good" "$s/out" "$s/status" && fail "the token appears in the output or the status"
ok "token saved: kept root-only (0600), private repository installs through the API"

# 19. A refused (expired) token: says so.
reset
echo "github_pat_$(printf 'b%.0s' $(seq 30))" >"$s/etc/github-token"
touch "$s/config/run-now"
run
[ "$code" != 0 ] && grep -q "refused the saved token" "$s/status/status.json" && [ "$(cat "$s/lib/marker")" = old ] || fail "an expired token was not reported"
ok "expired token: says to save a new one"

# 20. "clear" removes the token.
reset
echo clear >"$s/config/github-token"
run
[ ! -e "$s/etc/github-token" ] && grep -q "GitHub token removed" "$s/status/status.json" && [ "$(state token)" = none ] || fail "clear did not remove the token"
rm -f "$s/site/private"
ok "clear: token removed"
echo "all updater tests passed"
