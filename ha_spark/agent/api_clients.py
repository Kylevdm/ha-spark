"""Owner-managed, read-only API client credentials in the add-on's SQLite DB.

A token is an independent random selector and a 256-bit random secret, joined
by a dot. The selector indexes the row; only salted SHA-256 of the secret is
stored, with a random per-row salt and a constant-time digest comparison. No
persistent key is needed. Neither selector nor digest leaves this store except
for the selector embedded in the one-time create reply.

Use sqlite3 in worker threads: aiosqlite's DEBUG tracing includes bound values.
Authentication reads without creating the database or table. Its only write is
a conditional last-authenticated update, at most once per client per minute.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import time_ns
from typing import Any, Literal

CLIENT_NAME_PATTERN = r"^[a-z0-9_-]{1,32}$"
_TOKEN = re.compile(r"([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})", re.ASCII)
_MINUTE_NS = 60_000_000_000
_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_clients (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    selector TEXT NOT NULL UNIQUE,
    salt BLOB NOT NULL,
    token_hash BLOB NOT NULL,
    level TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    last_authenticated_at INTEGER,
    revoked_at INTEGER
)
"""


class ApiClientStoreError(ValueError):
    """An owner operation failed, with a fixed, secret-free reason."""


@dataclass(frozen=True)
class ApiClientPrincipal:
    id: int
    name: str
    level: Literal["read"]


@dataclass(frozen=True)
class ApiClientSummary:
    name: str
    level: Literal["read"]
    created_at: str
    last_authenticated_at: str | None
    revoked_at: str | None


def _validate_name(name: str) -> None:
    if re.fullmatch(CLIENT_NAME_PATTERN, name) is None:
        raise ApiClientStoreError("invalid client name")


def _timestamp(value: object) -> str:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ApiClientStoreError("API client store unavailable")
    return datetime.fromtimestamp(value // 1_000_000_000, UTC).isoformat()


def _summary(row: tuple[Any, ...]) -> ApiClientSummary:
    name, level, created, last_seen, revoked = row
    if not isinstance(name, str) or level != "read":
        raise ApiClientStoreError("API client store unavailable")
    _validate_name(name)
    return ApiClientSummary(name, "read", _timestamp(created),
                            None if last_seen is None else _timestamp(last_seen),
                            None if revoked is None else _timestamp(revoked))


def _digest(salt: bytes, secret: str) -> bytes:
    return hashlib.sha256(salt + secret.encode("ascii")).digest()


class ApiClientStore:
    def __init__(self, db_path: str) -> None:
        self.path = Path(db_path).absolute()

    def _connect(self, mode: Literal["ro", "rw", "rwc"]) -> sqlite3.Connection:
        return sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True)

    async def create(self, name: str) -> str:
        _validate_name(name)
        return await asyncio.to_thread(self._create, name)

    def _create(self, name: str) -> str:
        selector, secret = secrets.token_urlsafe(16), secrets.token_urlsafe(32)
        salt = secrets.token_bytes(32)
        try:
            with closing(self._connect("rwc")) as db, db:
                db.execute(_SCHEMA)
                # Only a name conflict is a duplicate (#902); check it in the same
                # transaction rather than guessing from an integrity failure, which
                # can also mean a damaged or mismatched table or a selector collision.
                if db.execute("SELECT 1 FROM api_clients WHERE name = ?",
                              (name,)).fetchone() is not None:
                    raise ApiClientStoreError("client name already exists")
                db.execute(
                    "INSERT INTO api_clients (name, selector, salt, token_hash, level, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (name, selector, salt, _digest(salt, secret), "read", time_ns()),
                )
        except (OSError, sqlite3.Error):
            raise ApiClientStoreError("API client store unavailable") from None
        return f"{selector}.{secret}"

    def _list(self) -> list[ApiClientSummary]:
        try:
            try:
                self.path.stat()
            except FileNotFoundError:
                return []
            with closing(self._connect("ro")) as db:
                if db.execute("SELECT 1 FROM sqlite_schema WHERE name = ?",
                              ("api_clients",)).fetchone() is None:
                    return []
                return [_summary(row) for row in db.execute(
                    "SELECT name, level, created_at, last_authenticated_at, revoked_at"
                    " FROM api_clients ORDER BY name"
                )]
        except (OSError, sqlite3.Error):
            raise ApiClientStoreError("API client store unavailable") from None

    async def list(self) -> list[ApiClientSummary]:
        return await asyncio.to_thread(self._list)

    async def set_level(self, name: str, level: str) -> None:
        _validate_name(name)
        if level != "read":
            raise ApiClientStoreError("invalid client level")
        await asyncio.to_thread(self._update, "UPDATE api_clients SET level = ? WHERE name = ?",
                                (level, name))

    async def revoke(self, name: str) -> None:
        _validate_name(name)
        await asyncio.to_thread(self._update,
                                "UPDATE api_clients SET revoked_at = coalesce(revoked_at, ?)"
                                " WHERE name = ?", (time_ns(), name))

    def _update(self, sql: str, params: tuple[str | int, str]) -> None:
        try:
            with closing(self._connect("rw")) as db, db:
                if db.execute(sql, params).rowcount != 1:
                    raise ApiClientStoreError("unknown API client")
        except (OSError, sqlite3.Error):
            raise ApiClientStoreError("API client store unavailable") from None

    async def authenticate(self, token: str) -> ApiClientPrincipal | None:
        """Resolve the raw token, without a Bearer prefix; all failures deny."""
        if not isinstance(token, str) or len(token) != 66:
            return None
        if (match := _TOKEN.fullmatch(token)) is None:
            return None
        return await asyncio.to_thread(self._authenticate, *match.groups())

    def _authenticate(self, selector: str, secret: str) -> ApiClientPrincipal | None:
        try:
            with closing(self._connect("ro")) as db:
                rows = db.execute(
                    "SELECT id, selector, salt, token_hash, name, level, created_at,"
                    " last_authenticated_at, revoked_at FROM api_clients WHERE selector = ?",
                    (selector,),
                ).fetchmany(2)
            if len(rows) != 1:
                return None
            client_id, stored_selector, salt, digest, *fields = rows[0]
            summary = _summary(tuple(fields))
            if (
                type(client_id) is not int or client_id < 1 or summary.revoked_at is not None
                or not isinstance(stored_selector, str)
                or not hmac.compare_digest(stored_selector.encode(), selector.encode())
                or not isinstance(salt, bytes) or len(salt) != 32
                or not isinstance(digest, bytes) or len(digest) != 32
                or not hmac.compare_digest(digest, _digest(salt, secret))
            ):
                return None
            now = time_ns()
            last_seen = fields[3]
            if last_seen is None or last_seen <= now - _MINUTE_NS:
                self._touch(client_id, selector, digest, now)
            return ApiClientPrincipal(client_id, summary.name, summary.level)
        except (OSError, sqlite3.Error, ApiClientStoreError):
            return None

    def _touch(self, client_id: int, selector: str, digest: bytes, now: int) -> None:
        """Best-effort coarse last-seen; a failed write never decides authentication."""
        try:
            with closing(self._connect("rw")) as db, db:
                db.execute(
                    "UPDATE api_clients SET last_authenticated_at = ?"
                    " WHERE id = ? AND selector = ? AND token_hash = ? AND revoked_at IS NULL"
                    " AND level = ? AND (last_authenticated_at IS NULL"
                    " OR last_authenticated_at <= ?)",
                    (now, client_id, selector, digest, "read", now - _MINUTE_NS),
                )
        except (OSError, sqlite3.Error):
            pass
