"""Record of every file copied off the camera, so nothing gets imported twice."""

import sqlite3
from datetime import datetime
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS imported_files (
    source_name   TEXT NOT NULL COLLATE NOCASE,  -- file name on the camera
    size          INTEGER NOT NULL,
    sha256        TEXT NOT NULL,
    library_path  TEXT NOT NULL,                 -- where it was filed, relative to the library root
    shot_at       TEXT,                          -- local recording time; NULL if the camera clock was wrong
    imported_at   TEXT NOT NULL,
    backed_up_at  TEXT,                          -- when rclone check last confirmed the cloud copy
    PRIMARY KEY (source_name, size)
)
"""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class ImportLog:
    def __init__(self, path: Path, create: bool = True):
        if create:
            path.parent.mkdir(parents=True, exist_ok=True)
        elif not path.exists():
            path = ":memory:"  # dry run on a new library: nothing imported yet, and nothing gets written
        self._db = sqlite3.connect(path)
        self._db.execute(_SCHEMA)
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(imported_files)")}
        if "backed_up_at" not in columns:  # logs from before the backup step existed
            self._db.execute("ALTER TABLE imported_files ADD COLUMN backed_up_at TEXT")

    def has(self, name: str, size: int) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM imported_files WHERE source_name = ? AND size = ?", (name, size)
        ).fetchone()
        return row is not None

    def add(self, name: str, size: int, sha256: str, library_path: str, shot_at: datetime | None) -> None:
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO imported_files "
                "(source_name, size, sha256, library_path, shot_at, imported_at) VALUES (?, ?, ?, ?, ?, ?)",
                (name, size, sha256, library_path, shot_at and shot_at.isoformat(), _now()),
            )

    def record_backup_check(self, verified: list[tuple[str, int]], failed: list[tuple[str, int]]) -> None:
        """Record which (file name, size) pairs rclone check confirmed in the cloud, and which it didn't."""
        sql = "UPDATE imported_files SET backed_up_at = ? WHERE source_name = ? AND size = ?"
        now = _now()
        with self._db:
            self._db.executemany(sql, [(now, name, size) for name, size in verified])
            self._db.executemany(sql, [(None, name, size) for name, size in failed])

    def set_library_path(self, name: str, size: int, library_path: str) -> None:
        """Record where a file is now, after `rename`."""
        with self._db:
            self._db.execute("UPDATE imported_files SET library_path = ? WHERE source_name = ? AND size = ?",
                             (library_path, name, size))

    def count_not_backed_up(self) -> int:
        return self._db.execute("SELECT count(*) FROM imported_files WHERE backed_up_at IS NULL").fetchone()[0]

    def close(self) -> None:
        self._db.close()
