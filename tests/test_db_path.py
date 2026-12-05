"""Existence checks for SQLite stores distinguish missing from inaccessible."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from ha_spark.energy.db_path import db_exists, table_present


def test_table_present_does_not_create_a_file_or_table(tmp_path: Path) -> None:
    path = tmp_path / "ledger #1.db"
    assert not table_present(path, "wanted")
    assert list(tmp_path.iterdir()) == []
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE existing (value INTEGER)")
        db.execute("CREATE VIEW wanted AS SELECT value FROM existing")
        db.commit()
        before = db.execute("SELECT * FROM sqlite_master").fetchall()
        assert not table_present(path, "missing")
        assert not table_present(path, "wanted")
        assert table_present(path, "existing")
        assert db.execute("SELECT * FROM sqlite_master").fetchall() == before
    assert list(tmp_path.iterdir()) == [path]


def test_db_exists_missing_file(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    assert not db_exists(db)
    assert not db_exists(tmp_path / "missing" / "test.db")


def test_db_exists_present_file(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    db.touch()
    assert db_exists(db)
    assert not db_exists(db / "test.db")  # A non-directory ancestor is also missing.


@pytest.mark.skipif(os.geteuid() == 0, reason="root can search the directory")
def test_db_exists_unsearchable_database_directory(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    db.touch()
    permissions = tmp_path.stat().st_mode
    tmp_path.chmod(0o600)
    try:
        with pytest.raises(PermissionError):
            db_exists(db)
    finally:
        tmp_path.chmod(permissions)
