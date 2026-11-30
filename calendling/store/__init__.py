"""The database: accounts, calendars and occurrences. Postgres in deployments, SQLite elsewhere."""

from __future__ import annotations

from .base import Store
from .postgres import PostgresStore
from .sqlite import SQLiteStore

__all__ = ["PostgresStore", "SQLiteStore", "Store", "open_store"]


def open_store(url: str) -> Store:
    if url.startswith(("postgres://", "postgresql://")):
        return PostgresStore(url)
    if url.startswith("sqlite://"):
        path = url.removeprefix("sqlite://")
        return SQLiteStore(path if path == ":memory:" else path.removeprefix("/"))
    raise ValueError("DATABASE_URL must start with postgresql:// or sqlite://")
