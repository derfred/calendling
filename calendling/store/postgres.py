"""The store in Postgres: what deployments run on."""

from __future__ import annotations

import threading

from .base import Store
from .schema import migrate

CONNECT_TIMEOUT_S = 5


class PostgresStore(Store):
    """One connection, reconnected if Postgres drops it."""

    def __init__(self, url: str):
        import psycopg
        from psycopg.rows import dict_row

        self._psycopg = psycopg
        self._url = url
        self._row_factory = dict_row
        self._lock = threading.RLock()
        self._conn = self._connect()

        def setup(execute):
            # Serialise schema creation between processes starting at the same time.
            execute("SELECT pg_advisory_xact_lock(hashtext('calendling.schema'))", ())
            migrate(execute, "DOUBLE PRECISION")

        self._transaction(setup)

    def _connect(self):
        return self._psycopg.connect(self._url, autocommit=True, row_factory=self._row_factory,
                                     connect_timeout=CONNECT_TIMEOUT_S)

    def _transaction(self, op):
        def execute(sql, params=()):
            cur = self._conn.execute(sql.replace("?", "%s"), params)
            return cur.fetchall() if cur.description else []

        with self._lock:
            if self._conn.closed:
                self._conn = self._connect()
            try:
                with self._conn.transaction():
                    return op(execute)
            except self._psycopg.OperationalError:
                # Stale connection (Postgres restarted, idle timeout): retry once on a fresh one.
                self._conn.close()
                self._conn = self._connect()
                with self._conn.transaction():
                    return op(execute)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
