"""The store in SQLite: development and tests."""

from __future__ import annotations

import sqlite3
import threading

from .base import Store
from .schema import migrate


class SQLiteStore(Store):
    def __init__(self, path: str):
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._transaction(lambda execute: migrate(execute, "REAL"))

    def _transaction(self, op):
        def execute(sql, params=()):
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                result = op(execute)
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
            return result

    def close(self) -> None:
        with self._lock:
            self._conn.close()
