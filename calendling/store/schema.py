"""The database schema: an append-only list of migrations applied on start."""

from __future__ import annotations

from typing import Callable

# Applied in order, each once. Append only: never edit a step that has shipped. A step is one or
# more `;`-separated statements, without `;` or `--` inside them. {float} is REAL on SQLite (8
# bytes) and DOUBLE PRECISION on Postgres (whose REAL is too coarse for epoch seconds).
MIGRATIONS: list[str] = [
    """
    CREATE TABLE accounts (
      id              TEXT PRIMARY KEY,
      provider        TEXT NOT NULL,
      name            TEXT NOT NULL,
      last_attempt_at {float},
      last_success_at {float},
      error           TEXT
    );
    CREATE TABLE tokens (
      account_id TEXT PRIMARY KEY,
      seed       TEXT NOT NULL,
      token      TEXT NOT NULL
    );
    CREATE TABLE calendars (
      id              TEXT PRIMARY KEY,
      account_id      TEXT NOT NULL,
      external_id     TEXT NOT NULL,
      name            TEXT NOT NULL,
      color           TEXT,
      position        INTEGER NOT NULL,
      last_attempt_at {float},
      last_success_at {float},
      error           TEXT,
      warning         TEXT,
      held_deletions  INTEGER NOT NULL DEFAULT 0,
      removed_at      {float}
    );
    CREATE TABLE occurrences (
      id          TEXT PRIMARY KEY,
      calendar_id TEXT NOT NULL,
      key         TEXT NOT NULL,
      uid         TEXT NOT NULL,
      title       TEXT NOT NULL,
      start_at    {float} NOT NULL,
      end_at      {float} NOT NULL,
      start_date  TEXT,
      end_date    TEXT,
      location    TEXT NOT NULL,
      description TEXT NOT NULL,
      url         TEXT NOT NULL,
      meeting_url TEXT NOT NULL,
      organizer   TEXT NOT NULL,
      status      TEXT NOT NULL,
      busy        INTEGER NOT NULL,
      response    TEXT NOT NULL,
      digest      TEXT NOT NULL,
      min_start   {float} NOT NULL,
      max_end     {float} NOT NULL,
      updated_at  {float} NOT NULL,
      deleted_at  {float}
    );
    CREATE INDEX occurrences_range ON occurrences(calendar_id, start_at);
    CREATE INDEX occurrences_uid ON occurrences(uid, start_at)
    """,
]


def statements(script: str) -> list[str]:
    return [s.strip() for s in script.split(";") if s.strip()]


def migrate(execute: Callable, float_type: str) -> None:
    """Bring the schema up to date. `execute(sql, params)` runs in one transaction and returns rows
    (as dicts) for a SELECT."""
    execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)", ())
    rows = execute("SELECT version FROM schema_version", ())
    if not rows:
        execute("INSERT INTO schema_version (version) VALUES (0)", ())
    version = rows[0]["version"] if rows else 0
    for step in MIGRATIONS[version:]:
        for stmt in statements(step.replace("{float}", float_type)):
            execute(stmt, ())
    if version < len(MIGRATIONS):
        execute("UPDATE schema_version SET version = ?", (len(MIGRATIONS),))
