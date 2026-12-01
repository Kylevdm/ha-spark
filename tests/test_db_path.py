"""Existence checks for SQLite stores distinguish missing from inaccessible."""

import os
from pathlib import Path

import pytest

from ha_spark.energy.db_path import db_exists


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
