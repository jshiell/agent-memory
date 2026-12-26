import itertools
import sqlite3
from contextlib import closing
from pathlib import Path


def back_up(path: Path, version: int) -> Path:
    """Copy the database beside itself, never replacing an earlier backup.

    Uses its own connection: a backup from a connection that is itself writing never finishes."""
    target = _free_backup_path(path, version)
    partial = path.with_name(path.name + ".bak.tmp")
    partial.unlink(missing_ok=True)
    partial.touch(mode=0o600)
    with closing(sqlite3.connect(path, timeout=30)) as source, closing(sqlite3.connect(partial)) as copy:
        source.backup(copy)
    partial.rename(target)
    return target


def _free_backup_path(path: Path, version: int) -> Path:
    first = path.with_name(f"{path.name}.v{version}.bak")
    numbered = (first.with_name(f"{first.name}.{n}") for n in itertools.count(2))
    return next(candidate for candidate in itertools.chain([first], numbered) if not candidate.exists())
