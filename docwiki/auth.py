"""The single login. Passwords are stored as scrypt hashes."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import sqlite3

from .db import now

MIN_PASSWORD_LENGTH = 10
_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return "scrypt${}${}${}${}${}".format(
        _N, _R, _P, base64.b64encode(salt).decode(), base64.b64encode(digest).decode()
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(
            password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=len(expected)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def generate_password() -> str:
    return secrets.token_urlsafe(15)


def set_password(conn: sqlite3.Connection, username: str, password: str, must_change: bool) -> None:
    conn.execute(
        "INSERT INTO users(username, password_hash, must_change_password, created_at) VALUES (?, ?, ?, ?)"
        " ON CONFLICT(username) DO UPDATE SET password_hash = excluded.password_hash,"
        " must_change_password = excluded.must_change_password",
        (username, hash_password(password), 1 if must_change else 0, now()),
    )


def check_login(conn: sqlite3.Connection, username: str, password: str) -> sqlite3.Row | None:
    row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if row is None:
        hash_password(password)  # spend the same time whether or not the user exists
        return None
    return row if verify_password(password, row["password_hash"]) else None


def user_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


# ---- API tokens ---------------------------------------------------------------
# For other programs (the wiki). A token is 256 random bits, so a plain SHA-256
# is enough to store it safely; only the hash is kept.

TOKEN_PREFIX = "dwk_"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_api_token(conn: sqlite3.Connection, name: str, read_only: bool = False) -> str:
    """Create a token and return it. This is the only time it can be read."""
    name = " ".join(name.split())
    if not name:
        raise ValueError("give the token a name, such as the program that will use it")
    if conn.execute("SELECT 1 FROM api_tokens WHERE name = ?", (name,)).fetchone():
        raise ValueError(f"a token named '{name}' already exists; revoke it first or pick another name")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    conn.execute("INSERT INTO api_tokens(name, token_hash, read_only, created_at) VALUES (?, ?, ?, ?)",
                 (name, _token_hash(token), 1 if read_only else 0, now()))
    return token


def check_api_token(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    if not token.startswith(TOKEN_PREFIX):
        return None
    row = conn.execute("SELECT * FROM api_tokens WHERE token_hash = ?", (_token_hash(token),)).fetchone()
    if row is not None and (row["last_used_at"] or "")[:16] != now()[:16]:   # at most one write a minute
        conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (now(), row["id"]))
    return row


def list_api_tokens(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT name, read_only, created_at, last_used_at FROM api_tokens ORDER BY name").fetchall()


def revoke_api_token(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("DELETE FROM api_tokens WHERE name = ?", (name,)).rowcount > 0
