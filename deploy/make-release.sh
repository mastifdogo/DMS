#!/bin/sh
# Builds the release tarball: dist/docwiki-<version>-linux-amd64.tar.gz, one
# top-level folder holding the app, its prompts, the lock file and deploy/.
#   deploy/make-release.sh v0.1.0
# The Python code is the same on every architecture; "linux-amd64" names what
# the template built from it is for.
set -eu
version=${1:?usage: deploy/make-release.sh VERSION   (e.g. v0.1.0)}
arch=${2:-amd64}
root=$(cd "$(dirname "$0")/.." && pwd)
name="docwiki-$version"
out="$root/dist"
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT

mkdir -p "$stage/$name" "$out"
cd "$root"
tar -cf - --exclude=__pycache__ --exclude='*.pyc' \
	docwiki prompts deploy docs README.md pyproject.toml requirements.lock requirements.in |
	tar -xf - -C "$stage/$name"
# The version the app reports is the release's.
plain=${version#v}
sed -i "s/^__version__ = .*/__version__ = \"$plain\"/" "$stage/$name/docwiki/__init__.py"
grep -q "^__version__ = \"$plain\"$" "$stage/$name/docwiki/__init__.py"

# Same bytes for the same commit: fixed order, owner and times.
epoch=$(git -C "$root" log -1 --format=%ct 2>/dev/null || date +%s)
tar -C "$stage" --sort=name --owner=0 --group=0 --numeric-owner --mtime="@$epoch" -cf - "$name" |
	gzip -n >"$out/$name-linux-$arch.tar.gz"
echo "$out/$name-linux-$arch.tar.gz"
