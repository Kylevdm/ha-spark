"""Distinguish missing SQLite stores from filesystem failures."""

import os
from pathlib import Path


def db_exists(path: str | Path) -> bool:
    """Return false only for a missing path; permission and other I/O errors propagate."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True
