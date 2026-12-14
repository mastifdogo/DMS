# Vendored from Ledger's NFSv4.2 client (mastifdogo/Bookeeping backend/src/nfs.ts), ported to Python.
"""A small NFSv4.2 client (RFC 8881 and 7862, over TCP) for backups to an NFS export.

Ported from Ledger's backend/src/nfs.ts (mastifdogo/Bookeeping). Standard
library only, synchronous and blocking: run it in a thread from async code.

The app runs in an unprivileged container, where NFS can't be mounted, so it
talks the protocol itself: one TCP connection to port 2049, a session
(EXCHANGE_ID, CREATE_SESSION, RECLAIM_COMPLETE), then COMPOUND calls that each
start with SEQUENCE, over up to eight slots so writes overlap. Credentials are
AUTH_SYS (a uid and gid, no password), usually with a Mapall user on the NAS.

NFS servers only accept connections from a reserved port (below 1024) unless
told otherwise ("Allow non-root mount" / insecure). So the client connects
from one, as the kernel's own client does: give the app's service
CAP_NET_BIND_SERVICE (and no other capability) for that. Without it, it falls
back to an ordinary port, and the NAS must allow non-root mounts.

Environment (tests): NFS_CLIENT_PORT=<port> to use another port than 2049;
NFS_CLIENT_RESERVED_PORT=0 to never try a reserved port.
"""

from __future__ import annotations

import errno
import os
import random
import re
import shutil
import socket
import struct
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, UTC

__all__ = [
    "NfsError", "NfsStatusError", "Entry", "NfsClient", "Target", "connect",
    "check_target", "label", "test_target", "save_backup", "list_backups",
    "fetch_backup", "backup_folder_name", "folder_time", "used_reserved_port",
    "NF4REG", "NF4DIR",
]

NFS = 100003
MINOR = 2
RESV_MIN, RESV_MAX = 665, 1023
NF4REG, NF4DIR = 1, 2


def _nfs_port() -> int:
    try:
        return int(os.environ.get("NFS_CLIENT_PORT", "")) or 2049
    except ValueError:
        return 2049


def _reserved_off() -> bool:
    return os.environ.get("NFS_CLIENT_RESERVED_PORT") == "0"


# Whether this process may connect from a reserved port: None until tried.
_reserved_ports: bool | None = None


def used_reserved_port() -> bool | None:
    """Whether the last connection came from a reserved port (None before any)."""
    return False if _reserved_off() else _reserved_ports


class NfsError(Exception):
    """Any failure, with a message a person can read (starts with "NFS: ")."""


class NfsStatusError(NfsError):
    """The server answered an operation with an NFS4ERR status."""

    def __init__(self, status: int, what: str):
        super().__init__(f"NFS: {what}: {NFS4ERR.get(status, f'error {status}')}")
        self.status = status


# ---------------------------------------------------------------------------
# XDR
# ---------------------------------------------------------------------------

class XdrWriter:
    def __init__(self) -> None:
        self.parts: list[bytes] = []

    def u32(self, v: int) -> XdrWriter:
        self.parts.append(struct.pack(">I", v & 0xFFFFFFFF))
        return self

    def u64(self, v: int) -> XdrWriter:
        self.parts.append(struct.pack(">Q", v & 0xFFFFFFFFFFFFFFFF))
        return self

    def i64(self, v: int) -> XdrWriter:
        self.parts.append(struct.pack(">q", int(v)))
        return self

    def bool(self, v: bool) -> XdrWriter:
        return self.u32(1 if v else 0)

    def fixed(self, b: bytes) -> XdrWriter:
        self.parts.append(bytes(b))
        pad = (4 - len(b) % 4) % 4
        if pad:
            self.parts.append(b"\0" * pad)
        return self

    def opaque(self, b: bytes) -> XdrWriter:
        return self.u32(len(b)).fixed(b)

    def string(self, s: str) -> XdrWriter:
        return self.opaque(s.encode("utf-8"))

    def buffer(self) -> bytes:
        return b"".join(self.parts)


class XdrReader:
    def __init__(self, b: bytes) -> None:
        self.b = memoryview(b)
        self.off = 0

    def _need(self, n: int) -> None:
        if self.off + n > len(self.b):
            raise NfsError("NFS: a reply from the server was cut short")

    def u32(self) -> int:
        self._need(4)
        (v,) = struct.unpack_from(">I", self.b, self.off)
        self.off += 4
        return v

    def u64(self) -> int:
        self._need(8)
        (v,) = struct.unpack_from(">Q", self.b, self.off)
        self.off += 8
        return v

    def i64(self) -> int:
        self._need(8)
        (v,) = struct.unpack_from(">q", self.b, self.off)
        self.off += 8
        return v

    def bool(self) -> bool:
        return self.u32() != 0

    def fixed(self, n: int) -> bytes:
        pad = (4 - n % 4) % 4
        self._need(n + pad)
        v = bytes(self.b[self.off:self.off + n])
        self.off += n + pad
        return v

    def opaque(self) -> bytes:
        return self.fixed(self.u32())

    def string(self) -> str:
        return self.opaque().decode("utf-8", "replace")

    @property
    def rest(self) -> int:
        return len(self.b) - self.off


# ---------------------------------------------------------------------------
# ONC RPC over TCP (RFC 5531), calls matched to replies by xid
# ---------------------------------------------------------------------------

AUTH_STAT = {
    1: "bad credentials",
    2: "credentials rejected; the export may only allow connections from a reserved port: "
       "allow non-root mounts (insecure) on the NAS, or give the app's service CAP_NET_BIND_SERVICE",
    3: "bad verifier",
    4: "verifier rejected",
    5: "credentials too weak; the export may need AUTH_SYS (sys) security",
}
ACCEPT_STAT = {
    1: "the server doesn't offer this program (is NFS turned on?)",
    2: "the server doesn't offer NFS version 4 (turn on NFSv4 on the NAS)",
    3: "the server doesn't support this call",
    4: "the server couldn't read a call",
    5: "the server had an error",
}


def _net_error(e: OSError, host: str, port: int) -> NfsError:
    if isinstance(e, socket.gaierror):
        return NfsError(f"NFS: the server's name {host} couldn't be found; use its IP address or full name")
    code = e.errno
    if isinstance(e, ConnectionRefusedError) or code == errno.ECONNREFUSED:
        return NfsError(f"NFS: {host} refused the connection on port {port} (is NFS turned on?)")
    if code in (errno.EHOSTUNREACH, errno.ENETUNREACH):
        return NfsError(f"NFS: {host} can't be reached")
    if isinstance(e, (TimeoutError, socket.timeout)) or code == errno.ETIMEDOUT:
        return NfsError(f"NFS: {host} didn't answer on port {port}")
    return NfsError(f"NFS: {e.strerror or e}")


class _Rpc:
    def __init__(self, sock: socket.socket, host: str, port: int) -> None:
        self.sock = sock
        self.host = host
        self.port = port
        self.xid = random.randrange(0x7FFFFFFF)
        self.replies: dict[int, bytes] = {}
        self.buf = b""
        self.closed: NfsError | None = None

    @classmethod
    def open(cls, host: str, port: int, timeout: float = 15.0) -> _Rpc:
        global _reserved_ports
        host = host.strip("[]")
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as e:
            raise _net_error(e, host, port) from None
        family, _, _, _, addr = infos[0]
        if not _reserved_off() and _reserved_ports is not False:
            span = RESV_MAX - RESV_MIN + 1
            start = random.randrange(span)
            for k in range(40):
                local = RESV_MIN + (start + k * 37) % span
                try:
                    sock = cls._connect(family, addr, timeout, local)
                except OSError as e:
                    if e.errno in (errno.EADDRINUSE, errno.EADDRNOTAVAIL):
                        continue
                    if e.errno in (errno.EACCES, errno.EPERM):
                        _reserved_ports = False
                        break
                    raise _net_error(e, host, port) from None
                _reserved_ports = True
                return cls(sock, host, port)
        try:
            sock = cls._connect(family, addr, timeout, None)
        except OSError as e:
            raise _net_error(e, host, port) from None
        return cls(sock, host, port)

    @staticmethod
    def _connect(family: int, addr: tuple, timeout: float, local: int | None) -> socket.socket:
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if local is not None:
                sock.bind(("::" if family == socket.AF_INET6 else "0.0.0.0", local))
            sock.settimeout(timeout)
            sock.connect(addr)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return sock
        except BaseException:
            sock.close()
            raise

    def send(self, prog: int, vers: int, proc: int, args: bytes, uid: int, gid: int) -> int:
        if self.closed:
            raise self.closed
        self.xid = (self.xid + 1) & 0xFFFFFFFF
        xid = self.xid
        w = XdrWriter().u32(xid).u32(0).u32(2).u32(prog).u32(vers).u32(proc)
        body = (XdrWriter().u32(int(time.time())).string(socket.gethostname()[:255])
                .u32(uid).u32(gid).u32(1).u32(gid).buffer())
        w.u32(1).opaque(body)
        w.u32(0).u32(0)  # verifier: AUTH_NONE
        msg = w.buffer() + args
        try:
            self.sock.sendall(struct.pack(">I", 0x80000000 | len(msg)) + msg)
        except OSError as e:
            self.closed = _net_error(e, self.host, self.port)
            raise self.closed from None
        return xid

    def _read_record(self, timeout: float) -> bytes:
        frags = []
        self.sock.settimeout(timeout)
        while True:
            head = self._read_exact(4)
            (h,) = struct.unpack(">I", head)
            frags.append(self._read_exact(h & 0x7FFFFFFF))
            if h & 0x80000000:
                return b"".join(frags)

    def _read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            try:
                d = self.sock.recv(max(65536, n - len(self.buf)))
            except TimeoutError:
                self.closed = NfsError(f"NFS: {self.host} stopped answering")
                raise self.closed from None
            except OSError as e:
                self.closed = _net_error(e, self.host, self.port)
                raise self.closed from None
            if not d:
                self.closed = NfsError(f"NFS: the server at {self.host}:{self.port} closed the connection")
                raise self.closed
            self.buf += d
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def wait(self, xid: int, timeout: float = 60.0) -> XdrReader:
        if self.closed:
            raise self.closed
        while xid not in self.replies:
            rec = self._read_record(timeout)
            if len(rec) >= 4:
                (got,) = struct.unpack_from(">I", rec)
                self.replies[got] = rec
        r = XdrReader(self.replies.pop(xid))
        r.u32()
        if r.u32() != 1:
            raise NfsError("NFS: the server sent something other than a reply")
        if r.u32() != 0:  # MSG_DENIED
            if r.u32() == 1:
                stat = r.u32()
                raise NfsError(f"NFS: the server refused the credentials ({AUTH_STAT.get(stat, f'auth error {stat}')})")
            raise NfsError("NFS: the server doesn't speak this RPC version")
        r.u32()  # verifier flavor
        r.opaque()
        accept = r.u32()
        if accept != 0:
            raise NfsError(f"NFS: {ACCEPT_STAT.get(accept, f'the call failed ({accept})')}")
        return r

    def close(self) -> None:
        if not self.closed:
            self.closed = NfsError("NFS: connection closed")
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# NFSv4.2
# ---------------------------------------------------------------------------

OP_CLOSE, OP_COMMIT, OP_CREATE, OP_GETATTR, OP_GETFH, OP_LOOKUP = 4, 5, 6, 9, 10, 15
OP_OPEN, OP_PUTFH, OP_PUTROOTFH, OP_READ, OP_READDIR, OP_REMOVE = 18, 22, 24, 25, 26, 28
OP_RENAME, OP_SAVEFH, OP_WRITE, OP_EXCHANGE_ID, OP_CREATE_SESSION = 29, 32, 38, 42, 43
OP_DESTROY_SESSION, OP_SEQUENCE, OP_DESTROY_CLIENTID, OP_RECLAIM_COMPLETE = 44, 53, 57, 58

A_TYPE, A_SIZE, A_FILEHANDLE, A_MODE, A_SPACE_AVAIL, A_TIME_MODIFY = 1, 4, 19, 33, 42, 53
A_OWNER, A_OWNER_GROUP = 36, 37
ENTRY_ATTRS = [A_TYPE, A_SIZE, A_TIME_MODIFY]

ERR_NOENT, ERR_EXIST, ERR_DELAY, ERR_GRACE = 2, 17, 10008, 10013
ERR_ACCESS = 13
ERR_MINOR_VERS_MISMATCH, ERR_COMPLETE_ALREADY = 10021, 10054

NFS4ERR = {
    1: "not permitted (check the export's owner or Mapall user)",
    2: "not found",
    5: "I/O error on the server",
    13: "permission denied (check the export's owner or Mapall user)",
    17: "already exists",
    20: "not a folder",
    21: "is a folder",
    22: "invalid argument",
    27: "file too large",
    28: "the export is full",
    30: "the export is read-only",
    63: "name too long",
    66: "folder not empty",
    69: "over quota",
    70: "stale file handle",
    10001: "bad file handle",
    10004: "not supported",
    10006: "server fault",
    10008: "the server is busy; try again",
    10013: "the server has just restarted; try again in a minute",
    10016: "the export doesn't allow AUTH_SYS (sys) security",
    10021: "the server doesn't offer NFS 4.2 (turn on NFSv4 on the NAS)",
    10052: "the server forgot the session",
}


@dataclass
class Entry:
    """A file or folder on the export. mtime is in seconds since the epoch."""
    name: str
    fh: bytes
    type: int
    size: int
    mtime: float

    @property
    def is_dir(self) -> bool:
        return self.type == NF4DIR

    @property
    def is_file(self) -> bool:
        return self.type == NF4REG


def _bitmap(w: XdrWriter, attrs: Iterable[int]) -> XdrWriter:
    words: list[int] = []
    for a in attrs:
        i = a >> 5
        while len(words) <= i:
            words.append(0)
        words[i] |= 1 << (a & 31)
    w.u32(len(words))
    for x in words:
        w.u32(x)
    return w


def _read_bitmap(r: XdrReader) -> set[int]:
    out = set()
    for i in range(r.u32()):
        x = r.u32()
        for b in range(32):
            if x & (1 << b):
                out.add(i * 32 + b)
    return out


def _read_fattr(r: XdrReader) -> dict:
    attrs = _read_bitmap(r)
    v = XdrReader(r.opaque())
    out: dict = {"type": 0, "size": 0, "mtime": 0.0}
    for a in sorted(attrs):
        if a == A_TYPE:
            out["type"] = v.u32()
        elif a == A_SIZE:
            out["size"] = v.u64()
        elif a == A_FILEHANDLE:
            out["fh"] = v.opaque()
        elif a == A_MODE:
            out["mode"] = v.u32() & 0o7777
        elif a == A_OWNER:
            out["owner"] = v.string()
        elif a == A_OWNER_GROUP:
            out["group"] = v.string()
        elif a == A_SPACE_AVAIL:
            out["avail"] = v.u64()
        elif a == A_TIME_MODIFY:
            sec = v.i64()
            out["mtime"] = sec + v.u32() / 1e9
        else:
            break  # not asked for: nothing after it can be read
    return out


def _set_attrs(w: XdrWriter, mode: int, size: int | None = None) -> XdrWriter:
    _bitmap(w, [A_MODE] if size is None else [A_SIZE, A_MODE])
    v = XdrWriter()
    if size is not None:
        v.u64(size)
    v.u32(mode)
    return w.opaque(v.buffer())


def _skip_change_info(r: XdrReader) -> None:
    r.bool()
    r.u64()
    r.u64()


# One operation of a COMPOUND: its number and a function writing its arguments.
Op = tuple[int, Callable[[XdrWriter], object] | None]


def _putfh(fh: bytes) -> Op:
    return (OP_PUTFH, lambda w: w.opaque(fh))


def _lookup(name: str) -> Op:
    return (OP_LOOKUP, lambda w: w.string(name))


def _getattr(attrs: list[int]) -> Op:
    return (OP_GETATTR, lambda w: _bitmap(w, attrs))


_GETFH: Op = (OP_GETFH, None)


class _Results:
    """The results of a COMPOUND, read one operation at a time."""

    def __init__(self, r: XdrReader, what: str) -> None:
        self.r = r
        self.what = what

    def next(self, op: int) -> XdrReader:
        got = self.r.u32()
        st = self.r.u32()
        if st != 0:
            raise NfsStatusError(st, self.what)
        if got != op:
            raise NfsError(f"NFS: {self.what}: the server answered operation {got} for {op}")
        return self.r


class _Busy(Exception):
    """SEQUENCE said NFS4ERR_DELAY: the slot wasn't used; send again."""


@dataclass
class _Pending:
    xid: int
    slot: int
    what: str


class NfsClient:
    """A connection to one export. Use connect() (a context manager)."""

    def __init__(self, rpc: _Rpc, uid: int, gid: int) -> None:
        self.rpc = rpc
        self.uid = uid
        self.gid = gid
        self.clientid = 0
        self.session = b"\0" * 16
        self.slots: list[int] = []  # next sequence id of each slot
        self.busy: set[int] = set()
        self.owner = f"nfsc-{socket.gethostname()}-{os.getpid()}-{random.getrandbits(48):x}".encode()
        self.root = b""
        self.read_max = 262144
        self.write_max = 262144

    # --- set-up and tear-down -------------------------------------------------

    @classmethod
    def connect(cls, server: str, export: str, uid: int, gid: int, timeout: float = 15.0) -> NfsClient:
        """Connects, starts a session and finds the export."""
        rpc = _Rpc.open(server, _nfs_port(), timeout)
        c = cls(rpc, uid, gid)
        try:
            c._start_session()
            c.root = c._export_handle(export)
        except BaseException:
            c.close()
            raise
        return c

    def __enter__(self) -> NfsClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _encode(self, ops: list[Op]) -> bytes:
        w = XdrWriter().string("").u32(MINOR).u32(len(ops))
        for op, args in ops:
            w.u32(op)
            if args:
                args(w)
        return w.buffer()

    def _read_compound(self, r: XdrReader, what: str) -> _Results:
        st = r.u32()
        r.string()  # tag
        count = r.u32()
        # A failed COMPOUND still carries the results up to the failing operation.
        # With none (refused outright, e.g. from a port the server doesn't accept), the status says why.
        if st == ERR_MINOR_VERS_MISMATCH or (st != 0 and count == 0):
            raise NfsStatusError(st, what)
        return _Results(r, what)

    def _bare(self, ops: list[Op], what: str, timeout: float = 30.0) -> _Results:
        """A COMPOUND without SEQUENCE (session set-up and tear-down)."""
        xid = self.rpc.send(NFS, 4, 1, self._encode(ops), self.uid, self.gid)
        return self._read_compound(self.rpc.wait(xid, timeout), what)

    def _start_session(self) -> None:
        verifier = struct.pack(">d", time.time() * 1000)
        res = self._bare([(OP_EXCHANGE_ID, lambda w: w.fixed(verifier).opaque(self.owner)
                           .u32(0x00010000).u32(0).u32(0))], "connecting")
        r = res.next(OP_EXCHANGE_ID)
        self.clientid = r.u64()
        seq = r.u32()

        def channel(w: XdrWriter, size: int, ops: int, reqs: int) -> None:
            w.u32(0).u32(size).u32(size).u32(0).u32(ops).u32(reqs).u32(0)

        def create(w: XdrWriter) -> None:
            w.u64(self.clientid).u32(seq).u32(0)
            channel(w, 1_049_600, 16, 8)  # fore channel
            channel(w, 8192, 2, 1)  # back channel (unused: no callbacks asked for)
            w.u32(0x40000000).u32(1).u32(0)  # callback program; AUTH_NONE

        r = self._bare([(OP_CREATE_SESSION, create)], "starting a session").next(OP_CREATE_SESSION)
        self.session = r.fixed(16)
        r.u32()  # sequence
        r.u32()  # flags
        r.u32()  # header padding
        max_req = r.u32()
        max_resp = r.u32()
        r.u32()  # cached
        r.u32()  # max operations
        n = max(1, min(8, r.u32()))
        self.slots = [1] * n
        self.write_max = max(1024, min(self.write_max, max_req - 1024))
        self.read_max = max(1024, min(self.read_max, max_resp - 1024))
        try:
            self._run([(OP_RECLAIM_COMPLETE, lambda w: w.bool(False))], "starting a session",
                      lambda res: res.next(OP_RECLAIM_COMPLETE))
        except NfsStatusError as e:
            if e.status != ERR_COMPLETE_ALREADY:
                raise

    def close(self) -> None:
        """Ends the session and the client id, then the connection. Never raises."""
        if self.slots and not self.rpc.closed:
            for ops in ([(OP_DESTROY_SESSION, lambda w: w.fixed(self.session))],
                        [(OP_DESTROY_CLIENTID, lambda w: w.u64(self.clientid))]):
                try:
                    xid = self.rpc.send(NFS, 4, 1, self._encode(ops), self.uid, self.gid)
                    self.rpc.wait(xid, 3.0)
                except NfsError:
                    break
        self.slots = []
        self.rpc.close()

    # --- COMPOUNDs in the session ----------------------------------------------

    def _free_slot(self) -> int | None:
        for i in range(len(self.slots)):
            if i not in self.busy:
                return i
        return None

    def _send(self, ops: list[Op], what: str) -> _Pending:
        slot = self._free_slot()
        if slot is None:
            raise NfsError("NFS: internal error: no free slot")
        seq = self.slots[slot]
        hi = len(self.slots) - 1
        sequence: Op = (OP_SEQUENCE, lambda w: w.fixed(self.session).u32(seq).u32(slot).u32(hi).bool(False))
        xid = self.rpc.send(NFS, 4, 1, self._encode([sequence, *ops]), self.uid, self.gid)
        self.busy.add(slot)
        return _Pending(xid, slot, what)

    def _recv(self, p: _Pending) -> _Results:
        try:
            res = self._read_compound(self.rpc.wait(p.xid, 60.0), p.what)
            try:
                r = res.next(OP_SEQUENCE)
            except NfsStatusError as e:
                if e.status == ERR_DELAY:
                    raise _Busy() from None
                raise
            r.fixed(16)
            for _ in range(5):
                r.u32()  # sequence, slot, highest and target slots, status flags
            self.slots[p.slot] += 1
            return res
        finally:
            self.busy.discard(p.slot)

    def _run(self, ops: list[Op], what: str, read: Callable[[_Results], object]):
        """Runs ops and reads their results; retries while the server is busy or restarting."""
        busy = 0
        attempt = 0
        while True:
            try:
                res = self._recv(self._send(ops, what))
            except _Busy:
                busy += 1
                if busy > 30:
                    raise NfsStatusError(ERR_DELAY, what) from None
                time.sleep(0.5)
                continue
            try:
                return read(res)
            except NfsStatusError as e:
                if e.status in (ERR_DELAY, ERR_GRACE) and attempt < 60:
                    attempt += 1
                    time.sleep(1.0)
                    continue
                raise

    # --- files and folders ------------------------------------------------------

    def _export_handle(self, export: str) -> bytes:
        parts = [p for p in export.split("/") if p]

        def read(res: _Results) -> bytes:
            res.next(OP_PUTROOTFH)
            for _ in parts:
                res.next(OP_LOOKUP)
            return res.next(OP_GETFH).opaque()

        try:
            return self._run([(OP_PUTROOTFH, None), *map(_lookup, parts), _GETFH], "the export", read)
        except NfsStatusError as e:
            if e.status == ERR_NOENT:
                raise NfsError(f"NFS: there is no export {export} on the server, or it isn't shared with this "
                               "computer (check the export's allowed hosts/networks)") from None
            raise

    def getattr(self, fh: bytes) -> Entry:
        def read(res: _Results) -> Entry:
            res.next(OP_PUTFH)
            a = _read_fattr(res.next(OP_GETATTR))
            return Entry("", fh, a["type"], a["size"], a["mtime"])
        return self._run([_putfh(fh), _getattr(ENTRY_ATTRS)], "reading attributes", read)

    def ownership(self, fh: bytes) -> tuple[str, str, int] | None:
        """(owner, group, mode) of a file or folder, as the server reports them; None if it won't say."""
        def read(res: _Results) -> tuple[str, str, int] | None:
            res.next(OP_PUTFH)
            a = _read_fattr(res.next(OP_GETATTR))
            if "mode" not in a:
                return None
            return a.get("owner", "?"), a.get("group", "?"), a["mode"]
        try:
            return self._run([_putfh(fh), _getattr([A_MODE, A_OWNER, A_OWNER_GROUP])], "reading the owner", read)
        except NfsError:
            return None

    def lookup(self, dir: bytes, name: str) -> Entry | None:
        """The entry name in dir, or None if there's none."""
        def read(res: _Results) -> Entry:
            res.next(OP_PUTFH)
            res.next(OP_LOOKUP)
            fh = res.next(OP_GETFH).opaque()
            a = _read_fattr(res.next(OP_GETATTR))
            return Entry(name, fh, a["type"], a["size"], a["mtime"])
        try:
            return self._run([_putfh(dir), _lookup(name), _GETFH, _getattr(ENTRY_ATTRS)], name, read)
        except NfsStatusError as e:
            if e.status == ERR_NOENT:
                return None
            raise

    def mkdir(self, dir: bytes, name: str) -> bytes:
        """Creates the folder name in dir (or finds it) and returns its handle."""
        def read(res: _Results) -> bytes:
            res.next(OP_PUTFH)
            r = res.next(OP_CREATE)
            _skip_change_info(r)
            _read_bitmap(r)
            return res.next(OP_GETFH).opaque()
        try:
            return self._run([_putfh(dir), (OP_CREATE, lambda w: _set_attrs(w.u32(NF4DIR).string(name), 0o755)),
                              _GETFH], f"creating {name}", read)
        except NfsStatusError as e:
            if e.status != ERR_EXIST:
                raise
        e2 = self.lookup(dir, name)
        if e2 is None:
            raise NfsError(f"NFS: {name} could not be created")
        if not e2.is_dir:
            raise NfsError(f"NFS: {name} exists and is not a folder")
        return e2.fh

    def mkdirp(self, rel: str) -> bytes:
        """Walks (creating as needed) a path of folders from the export."""
        fh = self.root
        for part in [p for p in rel.split("/") if p]:
            fh = self.mkdir(fh, part)
        return fh

    def walk(self, rel: str) -> bytes | None:
        """Walks a path of folders from the export without creating any; None when one is missing."""
        fh = self.root
        for part in [p for p in rel.split("/") if p]:
            e = self.lookup(fh, part)
            if e is None or not e.is_dir:
                return None
            fh = e.fh
        return fh

    def readdir(self, dir: bytes) -> list[Entry]:
        out: list[Entry] = []
        state = {"cookie": 0, "verf": b"\0" * 8}
        while True:
            cookie, verf = state["cookie"], state["verf"]
            op: Op = (OP_READDIR, lambda w, c=cookie, v=verf: _bitmap(w.u64(c).fixed(v).u32(16384).u32(65536),
                                                                     [*ENTRY_ATTRS, A_FILEHANDLE]))

            def read(res: _Results) -> bool:
                res.next(OP_PUTFH)
                r = res.next(OP_READDIR)
                state["verf"] = r.fixed(8)
                page = []
                while r.bool():
                    state["cookie"] = r.u64()
                    name = r.string()
                    a = _read_fattr(r)
                    if "fh" in a:
                        page.append(Entry(name, a["fh"], a["type"], a["size"], a["mtime"]))
                eof = r.bool()
                out.extend(page)
                return eof

            if self._run([_putfh(dir), op], "listing a folder", read):
                return out

    def remove(self, dir: bytes, name: str) -> None:
        def read(res: _Results) -> None:
            res.next(OP_PUTFH)
            res.next(OP_REMOVE)
        self._run([_putfh(dir), (OP_REMOVE, lambda w: w.string(name))], f"deleting {name}", read)

    def remove_tree(self, dir: bytes, name: str, depth: int = 0) -> None:
        """Deletes a file or a folder and everything in it; nothing if it isn't there."""
        e = self.lookup(dir, name)
        if e is None:
            return
        if e.is_dir and depth < 20:
            for c in self.readdir(e.fh):
                self.remove_tree(e.fh, c.name, depth + 1)
        self.remove(dir, name)

    def rename(self, from_dir: bytes, old: str, to_dir: bytes, new: str) -> None:
        def read(res: _Results) -> None:
            res.next(OP_PUTFH)
            res.next(OP_SAVEFH)
            res.next(OP_PUTFH)
            res.next(OP_RENAME)
        self._run([_putfh(from_dir), (OP_SAVEFH, None), _putfh(to_dir),
                   (OP_RENAME, lambda w: w.string(old).string(new))], f"renaming {old}", read)

    def free_bytes(self, fh: bytes | None = None) -> int | None:
        """Free bytes for this user (space_avail)."""
        def read(res: _Results) -> int | None:
            res.next(OP_PUTFH)
            return _read_fattr(res.next(OP_GETATTR)).get("avail")
        return self._run([_putfh(fh or self.root), _getattr([A_SPACE_AVAIL])], "reading free space", read)

    # --- reading and writing files ------------------------------------------------

    def _open_args(self, w: XdrWriter, access: int) -> XdrWriter:
        # seqid (unused in 4.1+), share access with WANT_NO_DELEG, deny none, the open owner.
        return w.u32(0).u32(access | 0x0400).u32(0).u64(self.clientid).opaque(self.owner)

    @staticmethod
    def _read_open(r: XdrReader) -> bytes:
        sid = r.fixed(16)
        _skip_change_info(r)
        r.u32()  # rflags
        _read_bitmap(r)  # attrset
        if r.u32() == 3:  # OPEN_DELEGATE_NONE_EXT
            if r.u32() in (1, 2):
                r.bool()
        return sid

    def _close_file(self, fh: bytes, sid: bytes, what: str) -> None:
        def read(res: _Results) -> None:
            res.next(OP_PUTFH)
            res.next(OP_CLOSE)
        try:
            self._run([_putfh(fh), (OP_CLOSE, lambda w: w.u32(0).fixed(sid))], what, read)
        except NfsError:
            pass

    @staticmethod
    def _write_op(sid: bytes, at: int, data: bytes) -> Op:
        return (OP_WRITE, lambda w: w.fixed(sid).u64(at).u32(0).opaque(data))

    @staticmethod
    def _read_write(res: _Results) -> tuple[int, bytes]:
        res.next(OP_PUTFH)
        r = res.next(OP_WRITE)
        n = r.u32()
        r.u32()  # committed
        return n, r.fixed(8)

    def _write_sync(self, fh: bytes, sid: bytes, at: int, data: bytes, name: str) -> bytes:
        verf = b""
        done = 0
        while done < len(data):
            n, verf = self._run([_putfh(fh), self._write_op(sid, at + done, data[done:])],
                                f"writing {name}", self._read_write)
            if n == 0:
                raise NfsError(f"NFS: writing {name}: the server wrote nothing")
            done += n
        return verf

    def upload(self, dir: bytes, name: str, src: str) -> None:
        """Copies a local file to name in dir (replacing one that's there), WRITEs overlapping over the slots."""
        def open_args(w: XdrWriter) -> None:
            self._open_args(w, 2)  # write
            w.u32(1).u32(0)  # OPEN4_CREATE, UNCHECKED4
            _set_attrs(w, 0o644, 0)  # emptied if it's there
            w.u32(0).string(name)  # CLAIM_NULL

        def read_open(res: _Results) -> tuple[bytes, bytes]:
            res.next(OP_PUTFH)
            sid = self._read_open(res.next(OP_OPEN))
            return sid, res.next(OP_GETFH).opaque()

        sid, fh = self._run([_putfh(dir), (OP_OPEN, open_args), _GETFH], f"creating {name}", read_open)
        restarted = NfsError("NFS: the server restarted during the backup; run it again")
        verf: bytes | None = None
        inflight: list[tuple[_Pending, int, bytes]] = []
        what = f"writing {name}"

        def finish(p: _Pending, at: int, data: bytes) -> bytes:
            try:
                n, v = self._read_write(self._recv(p))
            except (_Busy, NfsStatusError) as e:
                if isinstance(e, _Busy) or e.status in (ERR_DELAY, ERR_GRACE):
                    return self._write_sync(fh, sid, at, data, name)
                raise
            if n == 0:
                raise NfsError(f"NFS: writing {name}: the server wrote nothing")
            if n < len(data):
                v2 = self._write_sync(fh, sid, at + n, data[n:], name)
                if v2 != v:
                    raise restarted
            return v

        try:
            try:
                with open(src, "rb") as f:
                    offset = 0
                    while True:
                        chunk = f.read(self.write_max)
                        if not chunk:
                            break
                        if self._free_slot() is None:
                            v = finish(*inflight.pop(0))
                            if verf is not None and v != verf:
                                raise restarted
                            verf = verf or v
                        inflight.append((self._send([_putfh(fh), self._write_op(sid, offset, chunk)], what),
                                         offset, chunk))
                        offset += len(chunk)
                while inflight:
                    v = finish(*inflight.pop(0))
                    if verf is not None and v != verf:
                        raise restarted
                    verf = verf or v
            except BaseException:
                # Collect the replies still owed, so the connection stays in step for CLOSE.
                for p, _, _ in inflight:
                    try:
                        self._recv(p)
                    except (NfsError, _Busy):
                        pass
                raise

            def read_commit(res: _Results) -> bytes:
                res.next(OP_PUTFH)
                return res.next(OP_COMMIT).fixed(8)

            cv = self._run([_putfh(fh), (OP_COMMIT, lambda w: w.u64(0).u32(0))], f"saving {name}", read_commit)
            if verf is not None and verf != cv:
                raise restarted
        finally:
            self._close_file(fh, sid, f"closing {name}")

    def download(self, fh: bytes, dest: str, name: str = "") -> None:
        """Copies a file on the export to a local file (mode 0600)."""
        name = name or os.path.basename(dest)

        def open_args(w: XdrWriter) -> None:
            self._open_args(w, 1)  # read
            w.u32(0)  # OPEN4_NOCREATE
            w.u32(4)  # CLAIM_FH

        def read_open(res: _Results) -> bytes:
            res.next(OP_PUTFH)
            return self._read_open(res.next(OP_OPEN))

        sid = self._run([_putfh(fh), (OP_OPEN, open_args)], f"opening {name}", read_open)
        try:
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as out:
                offset = 0
                while True:
                    at = offset

                    def read(res: _Results) -> tuple[bool, bytes]:
                        res.next(OP_PUTFH)
                        r = res.next(OP_READ)
                        eof = r.bool()
                        return eof, r.opaque()

                    eof, data = self._run([_putfh(fh), (OP_READ, lambda w, a=at: w.fixed(sid).u64(a).u32(self.read_max))],
                                          f"reading {name}", read)
                    out.write(data)
                    offset += len(data)
                    if eof or not data:
                        break
        finally:
            self._close_file(fh, sid, f"closing {name}")


def connect(server: str, export: str, uid: int, gid: int, timeout: float = 15.0) -> NfsClient:
    """A connected client for `with connect(...) as c:`."""
    return NfsClient.connect(server, export, uid, gid, timeout)


# ---------------------------------------------------------------------------
# Backups: what an app's Settings → Backups needs (as Ledger's backup.ts)
# ---------------------------------------------------------------------------

@dataclass
class Target:
    """Where backups go: server:/export/directory, written as uid:gid."""
    server: str
    export: str
    directory: str = ""
    uid: int = 990
    gid: int = 990
    keep_days: int = 30
    extra: dict = field(default_factory=dict)


_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,252}[A-Za-z0-9])?$|^\[[0-9A-Fa-f:]+\]$")
_NAME_RE = re.compile(r'^[^\\/:*?"<>|;\x00-\x1f]{1,80}$')
_CTRL_RE = re.compile(r"[\x00-\x1f]")
SAFE_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._ ()-]{0,127}$")
_FOLDER_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._()+-]{0,127}$")


def check_target(server: str, export: str, directory: str = "", uid: object = 990, gid: object = 990,
                 keep_days: object = 30) -> tuple[Target, dict[str, str]]:
    """Tidies and checks settings from a form. Returns the target and {field: problem} (empty when fine)."""
    errors: dict[str, str] = {}
    server = (server or "").strip().rstrip("/")
    export = (export or "").strip()
    export = re.sub(r"(.)/+$", r"\1", export)
    directory = re.sub(r"^/+|/+$", "", (directory or "").strip().replace("\\", "/"))
    if not _HOST_RE.match(server):
        errors["server"] = "must be a server name or IP address, e.g. truenas.local or 192.168.1.20"
    if not export.startswith("/") or len(export) > 1000 or _CTRL_RE.search(export):
        errors["export"] = "must be the export's path, e.g. /mnt/tank/backups"
    if directory and (len(directory) > 200 or not all(_NAME_RE.match(d) and d not in (".", "..")
                                                      for d in directory.split("/"))):
        errors["directory"] = "must be a folder inside the export, e.g. dms/backups"

    def ident(k: str, v: object) -> int:
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 4294967294:
            errors[k] = "must be a number from 0 to 4294967294"
            return 990
        return v

    def days(v: object) -> int:
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 3650:
            errors["keep_days"] = "must be 1 to 3650 days"
            return 30
        return v

    t = Target(server, export, directory, ident("uid", uid), ident("gid", gid), days(keep_days))
    return t, errors


def label(t: Target) -> str:
    """server:/export/directory, for messages."""
    if not t.directory:
        return f"{t.server}:{t.export}"
    return f"{t.server}:{t.export}{'' if t.export.endswith('/') else '/'}{t.directory}"


def _connect(t: Target) -> NfsClient:
    return NfsClient.connect(t.server, t.export, t.uid, t.gid)


def _id(s: str) -> int | None:
    """A numeric owner as the server sends it ("1000" or "1000@domain"); None for a name."""
    m = re.match(r"^(\d+)(@.*)?$", s)
    return int(m.group(1)) if m else None


def access_hint(c: NfsClient, t: Target, app: str = "The app") -> str:
    """After NFS4ERR_ACCESS: who owns the deepest folder of the target that exists, and what to change."""
    fh, where = c.root, t.export
    for part in [p for p in t.directory.split("/") if p]:
        e = c.lookup(fh, part)
        if e is None or not e.is_dir:
            break
        fh, where = e.fh, f"{where.rstrip('/')}/{part}"
    info = c.ownership(fh)
    sends = f"uid {t.uid}, gid {t.gid}"
    if info is None:
        return (f". {app} writes as {sends}: on the NAS, set the export's Mapall User and Mapall Group to a user "
                f"that can write to {where}, or set {app}'s uid/gid to its owner's.")
    owner, group, mode = info
    uid, gid = _id(owner), _id(group)
    if uid == t.uid:
        allowed = bool(mode & 0o200)
    elif gid == t.gid:
        allowed = bool(mode & 0o020)
    elif uid is None or gid is None:
        allowed = None  # names: can't tell which class applies
    else:
        allowed = bool(mode & 0o002)
    said = f"{where} belongs to {owner}:{group} (mode {mode:o}) and {app} writes as {sends}"
    if allowed:
        return (f". {said}, which those permissions allow, so the NAS is changing or refusing the user: "
                "check the export's Maproot/Mapall settings and the dataset's ACL.")
    if uid == 0 or owner.split("@")[0] == "root":
        return (f". {said}. The folder belongs to root, which NFS clients don't get to be: on the NAS give "
                f"the dataset an ordinary owner with write permission (TrueNAS: Datasets > Permissions > Edit), "
                f"set the export's Mapall User and Group to that user, and set {app}'s NFS uid/gid to its ids.")
    fix_ids = f"{uid}/{gid}" if uid is not None and gid is not None else "the owner's"
    return (f". {said}. On the NAS, set the export's Mapall User and Mapall Group to {owner} and {group} "
            f"(TrueNAS: Shares > NFS > edit > Advanced Options), or set {app}'s NFS uid/gid to {fix_ids}.")


def _explain_access(c: NfsClient, t: Target, e: NfsStatusError, app: str) -> NfsError:
    if e.status != ERR_ACCESS:
        return e
    try:
        hint = access_hint(c, t, app)
    except NfsError:
        return e
    return NfsError(str(e) + hint)


def test_target(t: Target, app: str = "The app") -> tuple[bool, str, int | None]:
    """Settings' "Test": writes and deletes a small file. (ok, message for a person, free bytes)."""
    try:
        with _connect(t) as c:
            try:
                d = c.mkdirp(t.directory)
                with tempfile.NamedTemporaryFile("wb", delete=False) as f:
                    f.write(b"ok")
                    probe = f.name
                try:
                    c.upload(d, ".nfs-write-test", probe)
                    c.remove(d, ".nfs-write-test")
                finally:
                    os.unlink(probe)
            except NfsStatusError as e:
                raise _explain_access(c, t, e, app) from None
            try:
                free = c.free_bytes(d)
            except NfsError:
                free = None
        port = ""
        if used_reserved_port() is False:
            port = (f" {app} connected from an ordinary port (its service lacks CAP_NET_BIND_SERVICE), "
                    "so the NAS has to allow non-root mounts.")
        gib = f"; {free / 1024 ** 3:.1f} GiB free" if free is not None else ""
        return True, f"{label(t)} is writable{gib}.{port}", free
    except NfsError as e:
        msg = str(e)
        hint = ""
        if used_reserved_port() is False and re.search(r"not permitted|credentials rejected|too weak", msg):
            hint = (f" {app} could only connect from an ordinary port (its service lacks CAP_NET_BIND_SERVICE): "
                    "allow non-root mounts on the NAS, or update its systemd units.")
        return False, f"Can't write to {label(t)}: {msg}{hint}", None


test_target.__test__ = False  # not a pytest test


# Backup folders are named <prefix>-YYYY-MM-DD_HH-MM-SS+ZZZZ (local time and its UTC offset), as Ledger's.
_FOLDER_RE = re.compile(r"^([a-z0-9_]+(?:-[a-z0-9_]+)*?)-(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})([+-])(\d{2})(\d{2})$")


def backup_folder_name(prefix: str, at: datetime | None = None) -> str:
    """e.g. dms-2026-11-11_20-30-00-0600 (at defaults to now, in local time)."""
    at = (at or datetime.now().astimezone())
    if at.tzinfo is None:
        at = at.astimezone()
    off = at.utcoffset() or timedelta(0)
    mins = int(off.total_seconds() // 60)
    sign = "-" if mins < 0 else "+"
    mins = abs(mins)
    return f"{prefix}-{at:%Y-%m-%d_%H-%M-%S}{sign}{mins // 60:02d}{mins % 60:02d}"


def folder_time(name: str, prefixes: Iterable[str] | None = None) -> float | None:
    """The time (epoch seconds) in a backup folder's name, or None if it isn't one."""
    m = _FOLDER_RE.match(name)
    if not m or (prefixes is not None and m.group(1) not in set(prefixes)):
        return None
    y, mo, d, h, mi, s = (int(m.group(i)) for i in range(2, 8))
    try:
        local = datetime(y, mo, d, h, mi, s, tzinfo=UTC)
    except ValueError:
        return None
    off = (-1 if m.group(8) == "-" else 1) * (int(m.group(9)) * 60 + int(m.group(10)))
    return (local - timedelta(minutes=off)).timestamp()


def _items_folders(items: list[tuple[str, str]]) -> list[str]:
    dirs = set()
    for _, rel in items:
        parts = rel.split("/")[:-1]
        for k in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:k]))
    return sorted(dirs, key=lambda d: (d.count("/"), d))


def save_backup(t: Target, folder: str, items: list[tuple[str, str]], prefixes: Iterable[str] | None = None,
                now: float | None = None, app: str = "The app") -> str:
    """Puts a backup folder on the export and removes backups older than keep_days.

    items: (local path, path inside the folder with / between parts). The files go into
    .<folder>.tmp first, which is renamed when complete, so a half-written backup never
    looks complete. Old backup folders (by the time in their names; with prefixes, only
    those) are removed. Returns a sentence for the log.
    """
    if not _FOLDER_NAME.match(folder):
        raise NfsError(f"NFS: {folder} is not a usable folder name")
    for _, rel in items:
        if not rel or not all(SAFE_NAME.match(p) for p in rel.split("/")):
            raise NfsError(f"NFS: {rel} is not a usable file name")
    now = time.time() if now is None else now
    with _connect(t) as c:
        try:
            d = c.mkdirp(t.directory)
            tmp = f".{folder}.tmp"
            c.remove_tree(d, tmp)
            dirs = {"": c.mkdir(d, tmp)}
        except NfsStatusError as e:
            raise _explain_access(c, t, e, app) from None
        for sub in _items_folders(items):
            parent, _, leaf = sub.rpartition("/")
            dirs[sub] = c.mkdir(dirs[parent], leaf)
        for src, rel in items:
            parent, _, leaf = rel.rpartition("/")
            c.upload(dirs[parent], leaf, src)
        # A backup started in the same second (by hand, twice) replaces the first.
        c.remove_tree(d, folder)
        c.rename(d, tmp, d, folder)
        removed = 0
        for e in c.readdir(d):
            if e.name == folder or not e.is_dir:
                continue
            at = folder_time(e.name, prefixes)
            if at is not None and now - at > t.keep_days * 86400:
                c.remove_tree(d, e.name)
                removed += 1
    gone = f"; removed {removed} older than {t.keep_days} days" if removed else ""
    return f"Saved {folder} to {label(t)}{gone}."


def _tree_size(c: NfsClient, fh: bytes, depth: int = 0) -> int:
    size = 0
    for e in c.readdir(fh):
        if e.is_dir:
            size += _tree_size(c, e.fh, depth + 1) if depth < 5 else 0
        else:
            size += e.size
    return size


def list_backups(t: Target, prefixes: Iterable[str] | None = None, limit: int = 10) -> list[dict]:
    """The newest backup folders: [{name, size_bytes, modified_at (ISO 8601)}], newest first.

    Raises NfsError when the export can't be reached (Ledger shows an empty list then).
    """
    prefixes = list(prefixes) if prefixes is not None else None
    with _connect(t) as c:
        d = c.walk(t.directory)
        if d is None:
            return []
        found = [(folder_time(e.name, prefixes), e) for e in c.readdir(d) if e.is_dir]
        found = sorted(((at, e) for at, e in found if at is not None), key=lambda x: x[0], reverse=True)[:limit]
        return [{
            "name": e.name,
            "size_bytes": _tree_size(c, e.fh),
            "modified_at": datetime.fromtimestamp(e.mtime, UTC).isoformat().replace("+00:00", "Z"),
        } for _, e in found]


def fetch_backup(t: Target, name: str, dest: str, prefixes: Iterable[str] | None = None) -> None:
    """Copies a backup folder from the export into dest (emptied first; regular files only)."""
    if folder_time(name, prefixes) is None:
        raise NfsError(f"{name} is not a backup folder")
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest, mode=0o700, exist_ok=True)
    with _connect(t) as c:
        d = c.walk(t.directory)
        top = c.lookup(d, name) if d is not None else None
        if top is None or not top.is_dir:
            raise NfsError(f"{name} is no longer on {label(t)}")

        def walk(fh: bytes, local: str, depth: int) -> None:
            os.makedirs(local, mode=0o700, exist_ok=True)
            for e in c.readdir(fh):
                if not SAFE_NAME.match(e.name):
                    continue
                if e.is_dir:
                    if depth < 10:
                        walk(e.fh, os.path.join(local, e.name), depth + 1)
                elif e.is_file:
                    c.download(e.fh, os.path.join(local, e.name), e.name)

        walk(top.fh, dest, 0)
