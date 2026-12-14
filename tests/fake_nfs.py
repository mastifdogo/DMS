"""A fake NFSv4.2 server for tests, backed by a local directory that stands for
the server's root (so an export /mnt/tank/backups is the folder
<root>/mnt/tank/backups). Only the operations the client sends, with sessions
checked loosely: slots and sequence ids must be right. Ported from Ledger's
backend/test/fake-nfs.ts.

Point the client at it with NFS_CLIENT_PORT=<port>.
"""

from __future__ import annotations

import errno
import os
import socket
import socketserver
import struct
import threading

from dms.nfs_client import XdrReader, XdrWriter


class _NfsErr(Exception):
    def __init__(self, status: int):
        self.status = status


_ERRNO = {errno.ENOENT: 2, errno.EACCES: 13, errno.EEXIST: 17, errno.ENOTDIR: 20,
          errno.EISDIR: 21, errno.ENOTEMPTY: 66}


class FakeNfs:
    """minor: the NFSv4 minor version it speaks; secure: refuse clients on ports above 1023 with NFS4ERR_PERM."""

    def __init__(self, root: str, minor: int = 2, secure: bool = False) -> None:
        self.root = root
        self.minor = minor
        self.secure = secure
        self.uids: list[int] = []
        self.read_only: set[str] = set()  # folders (server paths) where creating anything is refused
        self.sessions = {"created": 0, "destroyed": 0}
        self.ports: list[int] = []
        self._handles: dict[bytes, str] = {}
        self._by_path: dict[str, bytes] = {}
        self._next = 1
        self._slots: dict[bytes, list[int]] = {}
        self._verf = b"fakeverf"
        self._stateids = 1
        self._lock = threading.Lock()
        fake = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                fake._serve(self.request, self.client_address[1])

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._srv = Server(("127.0.0.1", 0), Handler)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()

    # --- plumbing ---------------------------------------------------------------

    def _serve(self, sock: socket.socket, port: int) -> None:
        self.ports.append(port)
        buf = b""
        try:
            while True:
                d = sock.recv(65536)
                if not d:
                    return
                buf += d
                while len(buf) >= 4:
                    (h,) = struct.unpack_from(">I", buf)
                    n = h & 0x7FFFFFFF
                    if len(buf) < 4 + n:
                        break
                    rec, buf = buf[4:4 + n], buf[4 + n:]
                    with self._lock:  # calls are answered in order, one at a time
                        out = self._handle(rec, port)
                    sock.sendall(struct.pack(">I", 0x80000000 | len(out)) + out)
        except OSError:
            return

    def _fh(self, p: str) -> bytes:
        h = self._by_path.get(p)
        if h is None:
            h = struct.pack(">II", 0, self._next)
            self._next += 1
            self._by_path[p] = h
            self._handles[h] = p
        return h

    @staticmethod
    def _bits(r: XdrReader) -> set[int]:
        out = set()
        for i in range(r.u32()):
            x = r.u32()
            for b in range(32):
                if x & (1 << b):
                    out.add(i * 32 + b)
        return out

    def _fattr(self, w: XdrWriter, want: set[int], p: str) -> None:
        st = os.stat(p)
        have = [a for a in (1, 4, 19, 33, 36, 37, 42, 53) if a in want]
        words = [0, 0]
        for a in have:
            words[a >> 5] |= 1 << (a & 31)
        w.u32(2).u32(words[0]).u32(words[1])
        v = XdrWriter()
        for a in have:
            if a == 1:
                v.u32(2 if os.path.isdir(p) else 1)
            elif a == 4:
                v.u64(st.st_size)
            elif a == 19:
                v.opaque(self._fh(p))
            elif a == 33:
                v.u32(st.st_mode & 0o7777)
            elif a == 36:
                v.string(str(st.st_uid))
            elif a == 37:
                v.string(str(st.st_gid))
            elif a == 42:
                v.u64(400_000_000_000)
            elif a == 53:
                v.i64(int(st.st_mtime)).u32(0)
        w.opaque(v.buffer())

    @staticmethod
    def _cinfo(w: XdrWriter) -> XdrWriter:
        return w.bool(True).u64(0).u64(1)

    def _skip_attrs(self, r: XdrReader) -> int | None:
        attrs = self._bits(r)
        v = XdrReader(r.opaque())
        return v.u64() if 4 in attrs else None

    def _handle(self, rec: bytes, port: int) -> bytes:
        r = XdrReader(rec)
        xid = r.u32()
        r.u32()
        r.u32()
        prog, vers, proc = r.u32(), r.u32(), r.u32()
        flavor = r.u32()
        cred = r.opaque()
        r.u32()
        r.opaque()
        if flavor == 1:
            c = XdrReader(cred)
            c.u32()
            c.string()
            self.uids.append(c.u32())
        head = XdrWriter().u32(xid).u32(1).u32(0).u32(0).u32(0)
        if prog != 100003:
            return head.u32(1).buffer()
        if vers != 4:
            return head.u32(2).u32(3).u32(3).buffer()
        head.u32(0)
        return head.buffer() + (self._compound(r, port) if proc == 1 else b"")

    # --- COMPOUND ---------------------------------------------------------------

    def _compound(self, r: XdrReader, port: int) -> bytes:
        r.string()  # tag
        minor = r.u32()
        if self.secure and port >= 1024:
            return XdrWriter().u32(1).string("").u32(0).buffer()
        n = r.u32()
        if minor != self.minor:
            return XdrWriter().u32(10021).string("").u32(0).buffer()
        results: list[bytes] = []
        status = 0
        state = {"cur": None, "saved": None}

        def need() -> str:
            if not state["cur"]:
                raise _NfsErr(10020)
            return state["cur"]

        for _ in range(n):
            if status:
                break
            op = r.u32()
            w = XdrWriter().u32(op)
            try:
                body = self._op(op, r, need, state)
                w.u32(0)
                results.append(w.buffer() + body.buffer())
            except _NfsErr as e:
                status = e.status
                results.append(w.u32(status).buffer())
            except OSError as e:
                status = _ERRNO.get(e.errno, 5)
                results.append(w.u32(status).buffer())
        out = XdrWriter().u32(status).string("").u32(len(results))
        return out.buffer() + b"".join(results)

    def _op(self, op: int, r: XdrReader, need, state: dict) -> XdrWriter:
        body = XdrWriter()
        if op == 42:  # EXCHANGE_ID
            r.fixed(8)
            r.opaque()
            r.u32()
            r.u32()
            if r.u32():
                raise _NfsErr(22)
            body.u64(7).u32(1).u32(0x00010000).u32(0).u64(0).opaque(b"fake").opaque(b"fake").u32(0)
        elif op == 43:  # CREATE_SESSION
            r.u64()
            r.u32()
            r.u32()
            for _ in range(14):
                r.u32()
            self.sessions["created"] += 1
            sid = struct.pack(">I", self.sessions["created"]) + b"\0" * 12
            self._slots[sid] = [1, 1, 1, 1]
            # Small requests, so files take several WRITEs and READs; four slots.
            body.fixed(sid).u32(1).u32(0)
            body.u32(0).u32(5120).u32(5120).u32(0).u32(16).u32(4).u32(0)
            body.u32(0).u32(4096).u32(4096).u32(0).u32(2).u32(1).u32(0)
        elif op == 44:  # DESTROY_SESSION
            s = r.fixed(16)
            if self._slots.pop(s, None) is not None:
                self.sessions["destroyed"] += 1
        elif op == 57:  # DESTROY_CLIENTID
            r.u64()
        elif op == 53:  # SEQUENCE
            s = r.fixed(16)
            seq = r.u32()
            slot = r.u32()
            r.u32()
            r.bool()
            tab = self._slots.get(s)
            if tab is None:
                raise _NfsErr(10052)
            if slot >= len(tab) or tab[slot] != seq:
                raise _NfsErr(10063)
            tab[slot] += 1
            body.fixed(s).u32(seq).u32(slot).u32(3).u32(3).u32(0)
        elif op == 58:  # RECLAIM_COMPLETE
            r.bool()
        elif op == 24:  # PUTROOTFH
            state["cur"] = self.root
        elif op == 22:  # PUTFH
            p = self._handles.get(r.opaque())
            if p is None:
                raise _NfsErr(70)
            state["cur"] = p
        elif op == 32:  # SAVEFH
            state["saved"] = need()
        elif op == 10:  # GETFH
            body.opaque(self._fh(need()))
        elif op == 15:  # LOOKUP
            p = os.path.join(need(), r.string())
            os.stat(p)
            state["cur"] = p
        elif op == 9:  # GETATTR
            self._fattr(body, self._bits(r), need())
        elif op == 6:  # CREATE (folders only)
            if r.u32() != 2:
                raise _NfsErr(10007)
            p = os.path.join(need(), r.string())
            self._skip_attrs(r)
            if os.path.dirname(p) in self.read_only:
                raise _NfsErr(13)
            os.mkdir(p)
            state["cur"] = p
            self._cinfo(body).u32(0)
        elif op == 18:  # OPEN
            r.u32()
            r.u32()
            r.u32()
            r.u64()
            r.opaque()
            if r.u32() == 1:
                if r.u32() != 0:
                    raise _NfsErr(10004)  # only UNCHECKED
                size = self._skip_attrs(r)
                if r.u32() != 0:
                    raise _NfsErr(10004)  # CLAIM_NULL with create
                p = os.path.join(need(), r.string())
                if os.path.dirname(p) in self.read_only:
                    raise _NfsErr(13)
                with open(p, "ab") as f:
                    if size == 0:
                        f.truncate(0)
                state["cur"] = p
            else:
                if r.u32() != 4:
                    raise _NfsErr(10004)  # only CLAIM_FH
                os.stat(need())
            sid = struct.pack(">I", 1) + b"\0" * 8 + struct.pack(">I", self._stateids)
            self._stateids += 1
            body.fixed(sid)
            self._cinfo(body).u32(0).u32(0).u32(0)  # rflags, attrset, OPEN_DELEGATE_NONE
        elif op == 38:  # WRITE
            r.fixed(16)
            off = r.u64()
            r.u32()
            data = r.opaque()
            with open(need(), "r+b") as f:
                f.seek(off)
                f.write(data)
            body.u32(len(data)).u32(0).fixed(self._verf)
        elif op == 5:  # COMMIT
            r.u64()
            r.u32()
            body.fixed(self._verf)
        elif op == 25:  # READ
            r.fixed(16)
            off = r.u64()
            count = r.u32()
            with open(need(), "rb") as f:
                f.seek(off)
                data = f.read(count)
                size = os.fstat(f.fileno()).st_size
            body.bool(off + len(data) >= size).opaque(data)
        elif op == 4:  # CLOSE
            r.u32()
            body.fixed(r.fixed(16))
        elif op == 28:  # REMOVE
            p = os.path.join(need(), r.string())
            if os.path.isdir(p):
                os.rmdir(p)
            else:
                os.unlink(p)
            self._cinfo(body)
        elif op == 29:  # RENAME
            src = os.path.join(state["saved"], r.string())
            dst = os.path.join(need(), r.string())
            os.rename(src, dst)
            for h, p in list(self._handles.items()):
                if p == src or p.startswith(src + "/"):
                    np = dst + p[len(src):]
                    self._handles[h] = np
                    self._by_path.pop(p, None)
                    self._by_path[np] = h
            self._cinfo(self._cinfo(body))
        elif op == 26:  # READDIR: two entries a reply, so paging is exercised; cookies above 2^53.
            cookie = r.u64()
            r.fixed(8)
            r.u32()
            r.u32()
            want = self._bits(r)
            d = need()
            names = sorted(os.listdir(d))
            base = 1 << 60
            start = 0 if cookie == 0 else cookie - base
            body.fixed(self._verf)
            page = names[start:start + 2]
            for k, nm in enumerate(page):
                p = os.path.join(d, nm)
                body.bool(True).u64(base + start + k + 1).string(nm)
                self._fattr(body, want, p)
            body.bool(False).bool(start + len(page) >= len(names))
        else:
            raise _NfsErr(10044)
        return body


def start_fake_nfs(root: str, minor: int = 2, secure: bool = False) -> FakeNfs:
    return FakeNfs(root, minor, secure)
