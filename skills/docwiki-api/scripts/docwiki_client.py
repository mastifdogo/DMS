#!/usr/bin/env python3
"""A small client for the DocWiki API (/api/v1). Standard library only.

    from docwiki_client import DocWiki
    dw = DocWiki()                      # DOCWIKI_URL, DOCWIKI_TOKEN and DOCWIKI_CA from the environment
    dw = DocWiki("https://dms.lan", token, ca="/etc/mywiki/docwiki-root.crt")

DocWiki is served over HTTPS with a certificate from its own certificate
authority. Get its root once from http://<docwiki-name>/ca.crt, compare the
SHA-256 fingerprint with the one on DocWiki's console, and point DOCWIKI_CA
at the file. It is trusted in addition to the system's certificates. There is
no way to switch certificate checking off.

From a shell:  python docwiki_client.py status | search WORDS | get ID | upload FILE | ask "QUESTION"
"""

from __future__ import annotations

import json
import mimetypes
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Iterator


CERTIFICATE_HELP = "certificate not trusted: install DocWiki's root from /ca.crt and check its fingerprint"


class DocWikiError(Exception):
    """The API refused a request, or could not be reached. `status` is the
    HTTP status (0 when there was no answer at all). Three kinds to tell
    apart: `certificate_problem` (DocWiki answered, but its certificate is
    not trusted here), status 401 (bad token), and plain unreachable."""

    def __init__(self, status: int, detail: str, certificate_problem: bool = False, setup_problem: bool = False):
        if setup_problem:           # wrong address or settings: nothing was sent
            message = f"DocWiki client not set up: {detail}"
        elif certificate_problem:
            message = f"DocWiki {CERTIFICATE_HELP} ({detail})"
        elif status:
            message = f"DocWiki answered {status}: {detail}"
        else:
            message = f"DocWiki unreachable: {detail}"
        super().__init__(message)
        self.status = status
        self.detail = detail
        self.certificate_problem = certificate_problem
        self.setup_problem = setup_problem

    @property
    def retry_later(self) -> bool:
        """True when the same request may work later (NAS away, Claude paused,
        network trouble). A certificate problem never fixes itself."""
        return not (self.certificate_problem or self.setup_problem) and self.status in (0, 502, 503, 504)


class DocWiki:
    def __init__(self, url: str | None = None, token: str | None = None, timeout: float = 30.0,
                 ca: str | os.PathLike | None = None):
        url = url or os.environ.get("DOCWIKI_URL", "")
        self._token = token or os.environ.get("DOCWIKI_TOKEN", "")
        if not url or not self._token:
            raise DocWikiError(0, "set DOCWIKI_URL and DOCWIKI_TOKEN (create a token on the DocWiki machine "
                                  "with: docwiki api-token create <name>)", setup_problem=True)
        if not url.lower().startswith("https://"):
            raise DocWikiError(0, f"DOCWIKI_URL must start with https:// (got {url.split('://')[0]}://...). "
                                  "DocWiki no longer answers on http://...:8080; use https://<its name>",
                               setup_problem=True)
        self.base = url.rstrip("/")
        self.api = self.base + "/api/v1"
        self.timeout = timeout
        # The system's certificates plus DocWiki's own root. Verification and
        # the hostname check are always on.
        self._tls = ssl.create_default_context()
        ca = ca or os.environ.get("DOCWIKI_CA", "")
        if ca:
            try:
                self._tls.load_verify_locations(cafile=os.fspath(ca))
            except (OSError, ssl.SSLError) as exc:
                raise DocWikiError(0, f"DOCWIKI_CA: cannot load the root certificate {ca}: {exc}",
                                   certificate_problem=True) from None

    def __repr__(self) -> str:          # the token never appears in a repr or a log line
        return f"DocWiki({self.base!r})"

    # ---- plumbing ---------------------------------------------------------------

    def _request(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None,
                 data: bytes | None = None, content_type: str | None = None, timeout: float | None = None):
        if path.startswith("http"):
            # A full link is only followed back to DocWiki itself: the token goes nowhere else.
            if not (path == self.base or path.startswith(self.base + "/")):
                raise DocWikiError(0, f"refusing to send the token to another address: {path}", setup_problem=True)
            url = path
        else:
            url = self.base + path if path.startswith("/api/") else self.api + path
        if params:
            query = {key: value for key, value in params.items() if value not in (None, "")}
            if query:
                url += "?" + urllib.parse.urlencode(query)
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        if body is not None:
            data, content_type = json.dumps(body).encode(), "application/json"
        if content_type:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            return self._opener().open(request, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                detail = json.loads(raw).get("detail", raw)
            except ValueError:
                detail = raw
            raise DocWikiError(exc.code, detail if isinstance(detail, str) else json.dumps(detail)) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise DocWikiError(0, reason.verify_message or str(reason), certificate_problem=True) from None
            raise DocWikiError(0, str(reason)) from None

    def _opener(self) -> urllib.request.OpenerDirector:
        # No redirects: an https address never needs one, and following one
        # could carry the token to plain http or to another machine.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        return urllib.request.build_opener(urllib.request.HTTPSHandler(context=self._tls), NoRedirect)

    def _json(self, method: str, path: str, **kwargs):
        with self._request(method, path, **kwargs) as response:
            return json.loads(response.read())

    # ---- reading (free and fast) ------------------------------------------------

    def status(self) -> dict:
        return self._json("GET", "/status")

    def documents(self, *, q: str = "", tag: str = "", doc_type: str = "", correspondent: str = "",
                  date_from: str = "", date_to: str = "", updated_since: str = "", page_size: int = 100,
                  max_results: int | None = None) -> Iterator[dict]:
        """Search or list, following the paging for you."""
        offset, seen = 0, 0
        while True:
            page = self._json("GET", "/documents", params=dict(
                q=q, tag=tag, doc_type=doc_type, correspondent=correspondent, date_from=date_from, date_to=date_to,
                updated_since=updated_since, limit=page_size, offset=offset))
            for doc in page["documents"]:
                yield doc
                seen += 1
                if max_results is not None and seen >= max_results:
                    return
            if not page["has_more"]:
                return
            offset += page_size

    def document(self, document_id: int) -> dict:
        """Full details and the text of every page."""
        return self._json("GET", f"/documents/{document_id}")

    def tags(self) -> list[dict]:
        return self._json("GET", "/tags")["tags"]

    def correspondents(self) -> list[dict]:
        return self._json("GET", "/correspondents")["correspondents"]

    def download(self, link: str, target: str | Path) -> Path:
        """Save a file to disk. `link` is one from a document: links.original,
        links.archive, or a page's image. Raises DocWikiError(503) while the NAS is away."""
        target = Path(target)
        with self._request("GET", link, timeout=max(self.timeout, 120)) as response, open(target, "wb") as handle:
            while chunk := response.read(1024 * 1024):
                handle.write(chunk)
        return target

    def fetch(self, link: str) -> tuple[bytes, str]:
        """A file's bytes and content type, to pass on to a browser from your own server."""
        with self._request("GET", link, timeout=max(self.timeout, 120)) as response:
            return response.read(), response.headers.get("Content-Type", "application/octet-stream")

    # ---- changing (needs a full-access token) -----------------------------------

    def update(self, document_id: int, **changes) -> dict:
        """Change title, summary, document_date, correspondent, doc_type or tags.
        Send only what the person changed. `tags` replaces the whole list."""
        return self._json("PATCH", f"/documents/{document_id}", body=changes)

    def upload(self, path: str | Path, *, local_only: bool = False, name: str | None = None) -> dict:
        """Returns {"duplicate": bool, "document": {...}}. Processing happens
        afterwards: see wait_until_processed."""
        path = Path(path)
        name = name or path.name
        boundary = uuid.uuid4().hex
        kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
        safe = name.replace('"', "_").replace("\r", "_").replace("\n", "_")
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="local_only"\r\n\r\n'
            f'{"true" if local_only else "false"}\r\n'.encode(),
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe}"\r\n'
            f"Content-Type: {kind}\r\n\r\n".encode(),
            path.read_bytes(),
            f"\r\n--{boundary}--\r\n".encode(),
        ]
        return self._json("POST", "/documents", data=b"".join(parts),
                          content_type=f"multipart/form-data; boundary={boundary}", timeout=max(self.timeout, 300))

    def wait_until_processed(self, document_id: int, timeout: float = 900, every: float = 5) -> dict:
        """Poll until OCR has finished. Returns the document; its status is "done" or "error"."""
        deadline = time.monotonic() + timeout
        while True:
            doc = self.document(document_id)
            if doc["status"] in ("done", "error"):
                return doc
            if time.monotonic() > deadline:
                raise DocWikiError(0, f"document {document_id} is still {doc['status']} after {timeout:.0f}s")
            time.sleep(every)

    # ---- Claude (slow, and costs the owner money: call when a person asks) -------

    def ask(self, question: str) -> dict:
        """Check result["status"]: answered | not_found | no_match | documents_only | refused | error."""
        return self._json("POST", "/ask", body={"question": question}, timeout=max(self.timeout, 300))

    def summary(self, kind: str, value: str) -> dict:
        """A Markdown summary page for a tag or a correspondent. Nothing is stored
        in DocWiki: save it yourself, as a draft for a person to check."""
        return self._json("POST", "/summaries", body={"kind": kind, "value": value}, timeout=max(self.timeout, 300))


def _main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print(__doc__)
        return 0
    try:
        dw = DocWiki()
        command, rest = argv[1], argv[2:]
        if command == "status":
            out = dw.status()
        elif command == "search":
            out = [{key: doc[key] for key in ("id", "title", "document_date", "correspondent", "tags", "local_only")}
                   for doc in dw.documents(q=" ".join(rest), max_results=20)]
        elif command == "get" and rest:
            out = dw.document(int(rest[0]))
        elif command == "upload" and rest:
            out = dw.upload(rest[0])
        elif command == "ask" and rest:
            out = dw.ask(" ".join(rest))
        else:
            print(__doc__)
            return 2
    except DocWikiError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
