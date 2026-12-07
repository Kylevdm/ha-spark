"""Distinguish missing SQLite stores from filesystem failures."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path


def db_exists(path: str | Path) -> bool:
    """Return false only for a missing path; permission and other I/O errors propagate."""
    try:
        os.stat(Path(path))  # Normalised as the readers' Path(...).resolve() is.
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def table_present(path: str | Path, table: str) -> bool:
    """Whether the SQLite file and ``table`` exist, read-only; never creates either.

    False for a missing file or table. Other I/O and SQLite errors propagate, so the
    caller reports the source as unreadable.
    """
    if not db_exists(path):
        return False
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        row = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,),
        ).fetchone()
    return row is not None
