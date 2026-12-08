# Common tasks. VERSION names the release: make release VERSION=v0.1.0
VERSION ?= v0.0.0-dev
PYTHON ?= .venv/bin/python

.PHONY: test test-update release template check test-template

test:
	$(PYTHON) -m pytest -q

# The updater against a pretend GitHub: no root, no network.
test-update:
	deploy/test-update.sh

release:
	deploy/make-release.sh $(VERSION)

# Needs root, mmdebstrap, zstd and Debian's archive keyring.
template: release
	deploy/lxc-template/build-lxc-template.sh --version $(VERSION) --release dist/docwiki-$(VERSION)-linux-amd64.tar.gz

check:
	python3 deploy/lxc-template/check-template.py dist/debian-13-docwiki_$(VERSION)_amd64.tar.zst \
		--require usr/local/bin/docwiki --require opt/docwiki/venv/bin/uvicorn --require usr/bin/tesseract \
		--require usr/bin/ocrmypdf --require usr/bin/pdftoppm --require usr/local/sbin/docwiki-update

# Needs root. First boot in a chroot of the built template.
test-template:
	deploy/lxc-template/test-firstboot.sh dist/debian-13-docwiki_$(VERSION)_amd64.tar.zst
