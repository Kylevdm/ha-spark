"""API client credentials at the SQLite store seam."""

import ast
import asyncio
import sqlite3
from pathlib import Path

import pytest

from ha_spark.agent import api_clients
from ha_spark.agent.api_clients import ApiClientStore, ApiClientStoreError


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    now = [1_800_000_000_000_000_000]
    monkeypatch.setattr(api_clients, "time_ns", lambda: now[0])
    return now


async def test_client_lifecycle_and_secret_storage(tmp_path: Path, caplog):
    path = tmp_path / "test.db"
    store = ApiClientStore(str(path))
    assert await store.list() == []
    assert not path.exists()
    assert await store.authenticate("A" * 22 + "." + "B" * 43) is None
    assert not path.exists()

    with caplog.at_level("DEBUG"):
        token = await store.create("dashboard")
        other = await store.create("reader")
        assert token != other
        selector, secret = token.split(".")
        assert len(secret) >= 43
        assert (await store.list())[0].last_authenticated_at is None
        restarted = ApiClientStore(str(path))
        principal = await restarted.authenticate(token)
        assert principal is not None
        assert (principal.name, principal.level) == ("dashboard", "read")
        assert await store.authenticate(selector + "." + ("Z" if secret[0] != "Z" else "Y")
                                        + secret[1:]) is None
        for invalid in ("", "legacy-token", "é" + token, token + "\n", selector):
            assert await store.authenticate(invalid) is None
        await store.set_level("dashboard", "read")
        await store.revoke("dashboard")
        assert await restarted.authenticate(token) is None
        assert await restarted.authenticate(other) is not None

    rows = await store.list()
    assert rows[0].name == "dashboard"
    assert rows[0].revoked_at == rows[0].last_authenticated_at == rows[0].created_at
    assert rows[1].revoked_at is None
    with sqlite3.connect(path) as db:
        dump = "\n".join(db.iterdump())
        (digest,) = db.execute("SELECT token_hash FROM api_clients WHERE name = ?",
                               ("dashboard",)).fetchone()
    for canary in (token, secret, other):
        assert canary not in dump
    for canary in (token, secret, other, selector, digest.hex()):
        assert canary not in repr(rows) + caplog.text


async def test_invalid_client_management_does_not_echo_input(tmp_path: Path):
    store = ApiClientStore(str(tmp_path / "test.db"))
    await store.create("dashboard")
    for invalid in ("", "X" * 33, "line\nbreak", "dáshboard", "dashboard"):
        with pytest.raises(ApiClientStoreError, match="^invalid|^client name already exists"):
            await store.create(invalid)
    with pytest.raises(ApiClientStoreError, match="^invalid client level$"):
        await store.set_level("dashboard", "CANARY-LEVEL")
    assert (await store.list())[0].level == "read"


async def test_last_authenticated_is_coarse(tmp_path: Path, frozen_clock):
    path = tmp_path / "test.db"
    store = ApiClientStore(str(path))
    token = await store.create("dashboard")
    assert await store.authenticate(token) is not None
    first = (await store.list())[0].last_authenticated_at
    previous = path.read_bytes()
    frozen_clock[0] += 59_999_999_999
    assert await store.authenticate(token) is not None
    assert path.read_bytes() == previous
    assert (await store.list())[0].last_authenticated_at == first
    frozen_clock[0] += 1
    assert all(await asyncio.gather(*(store.authenticate(token) for _ in range(5))))
    assert (await store.list())[0].last_authenticated_at != first


async def test_unusable_store_denies_authentication(tmp_path: Path):
    path = tmp_path / "test.db"
    store = ApiClientStore(str(path))
    token = await store.create("dashboard")
    with sqlite3.connect(path) as db:
        db.execute("UPDATE api_clients SET level = ?", ("act",))
    assert await store.authenticate(token) is None
    with sqlite3.connect(path) as db:
        db.execute("UPDATE api_clients SET level = ?, last_authenticated_at = ?",
                   ("read", "not-a-timestamp"))
    assert await store.authenticate(token) is None
    path.write_bytes(b"not a database")
    assert await store.authenticate(token) is None
    path.unlink()
    assert await store.authenticate(token) is None
    assert not path.exists()


async def test_failed_last_seen_write_does_not_deny_a_valid_token(tmp_path: Path):
    store = ApiClientStore(str(tmp_path / "ha_spark.db"))
    token = await store.create("dashboard")
    (tmp_path / "ha_spark.db").chmod(0o444)
    try:
        principal = await store.authenticate(token)
    finally:
        (tmp_path / "ha_spark.db").chmod(0o644)
    assert principal is not None and principal.name == "dashboard"
    assert (await store.list())[0].last_authenticated_at is None


async def test_case_changed_selector_or_non_string_token_is_denied(tmp_path: Path):
    store = ApiClientStore(str(tmp_path / "ha_spark.db"))
    token = await store.create("dashboard")
    selector, secret = token.split(".")
    flipped = selector.swapcase()
    if flipped != selector:
        assert await store.authenticate(f"{flipped}.{secret}") is None
    assert await store.authenticate(None) is None  # type: ignore[arg-type]
    assert await store.authenticate(token.encode()) is None  # type: ignore[arg-type]
    assert await store.authenticate(token) is not None


async def test_duplicate_and_revoked_names_stay_taken(tmp_path: Path):
    store = ApiClientStore(str(tmp_path / "test.db"))
    await store.create("dashboard")
    with pytest.raises(ApiClientStoreError, match="^client name already exists$"):
        await store.create("dashboard")
    await store.revoke("dashboard")
    with pytest.raises(ApiClientStoreError, match="^client name already exists$"):
        await store.create("dashboard")


async def test_create_on_a_broken_table_is_unavailable_not_a_duplicate(tmp_path: Path):
    # An extra NOT NULL column without a default: the store is broken, the name is free.
    path = tmp_path / "test.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE api_clients ("
            "id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, selector TEXT NOT NULL UNIQUE,"
            " salt BLOB NOT NULL, token_hash BLOB NOT NULL, level TEXT NOT NULL,"
            " created_at INTEGER NOT NULL, last_authenticated_at INTEGER, revoked_at INTEGER,"
            " extra BLOB NOT NULL)"
        )
    store = ApiClientStore(str(path))
    with pytest.raises(ApiClientStoreError, match="^API client store unavailable$"):
        await store.create("dashboard")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT 1 FROM api_clients").fetchone() is None


def test_credential_store_has_no_path_to_device_writes():
    tree = ast.parse(Path(api_clients.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name.split('.')[0] != "ha_spark" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and (node.module or "").split('.')[0] != "ha_spark"
        elif isinstance(node, ast.Attribute):
            assert node.attr != "call_service"
