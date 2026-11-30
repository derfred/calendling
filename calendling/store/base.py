"""Persistence: every query, written once for both backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable, Sequence
from zoneinfo import ZoneInfo

from ..model import Fetched, Occurrence, SourceCalendar, Window, calendar_id, occurrence_id

# Providers differ on events that touch the window's edge, so absence there proves nothing.
EDGE_S = 86400.0
# More deletions than this in one sync, and more than half of what the window held, are applied only
# when the next sync finds the same: a provider that answers with an empty list loses nothing.
HOLD_ABOVE = 10

_COLUMNS = ("id", "calendar_id", "key", "uid", "title", "start_at", "end_at", "start_date", "end_date", "location",
            "description", "url", "meeting_url", "organizer", "status", "busy", "response", "digest",
            "min_start", "max_end", "updated_at", "deleted_at")
_UPSERT = (
    f"INSERT INTO occurrences ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' for _ in _COLUMNS)}) "
    "ON CONFLICT (id) DO UPDATE SET " + ", ".join(f"{c} = excluded.{c}" for c in _COLUMNS[3:])
)

Execute = Callable[..., list[dict[str, Any]]]


class Store(ABC):
    """Queries use `?` placeholders; a backend runs them in a transaction."""

    @abstractmethod
    def _transaction(self, op: Callable[[Execute], Any]) -> Any:
        """Run `op(execute)` in one transaction. It may run twice if the connection was lost."""

    @abstractmethod
    def close(self) -> None: ...

    def _fetch(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        return self._transaction(lambda execute: execute(sql, params))

    def ping(self) -> None:
        """Raises if the database does not answer."""
        self._fetch("SELECT 1")

    # --- tokens -----------------------------------------------------------------------------

    def token(self, account_id: str) -> dict[str, Any] | None:
        rows = self._fetch("SELECT seed, token FROM tokens WHERE account_id = ?", (account_id,))
        return rows[0] if rows else None

    def save_token(self, account_id: str, seed: str, token: str) -> None:
        self._fetch("INSERT INTO tokens (account_id, seed, token) VALUES (?, ?, ?) "
                    "ON CONFLICT (account_id) DO UPDATE SET seed = excluded.seed, token = excluded.token",
                    (account_id, seed, token))

    # --- accounts and calendars -------------------------------------------------------------

    def set_accounts(self, accounts: Sequence[tuple[str, str, str]], now: float) -> None:
        """The configured accounts, as (id, provider, name). Others are forgotten, with their tokens
        and calendars."""
        def op(execute: Execute) -> None:
            keep = {a[0] for a in accounts}
            for account in accounts:
                execute("INSERT INTO accounts (id, provider, name) VALUES (?, ?, ?) "
                        "ON CONFLICT (id) DO UPDATE SET provider = excluded.provider, name = excluded.name", account)
            for row in execute("SELECT id FROM accounts"):
                if row["id"] not in keep:
                    execute("DELETE FROM accounts WHERE id = ?", (row["id"],))
                    execute("DELETE FROM tokens WHERE account_id = ?", (row["id"],))
                    execute("UPDATE calendars SET removed_at = ? WHERE account_id = ? AND removed_at IS NULL",
                            (now, row["id"]))
        self._transaction(op)

    def accounts(self) -> list[dict[str, Any]]:
        return self._fetch("SELECT * FROM accounts ORDER BY id")

    def account_result(self, account_id: str, now: float, error: str | None) -> None:
        if error is None:
            self._fetch("UPDATE accounts SET last_attempt_at = ?, last_success_at = ?, error = NULL WHERE id = ?",
                        (now, now, account_id))
        else:
            self._fetch("UPDATE accounts SET last_attempt_at = ?, error = ? WHERE id = ?", (now, error, account_id))

    def set_calendars(self, account_id: str, calendars: Sequence[SourceCalendar], now: float) -> None:
        """The account's calendars. Others it had are marked removed; their events stay, hidden."""
        def op(execute: Execute) -> None:
            keep = set()
            for position, c in enumerate(calendars):
                cid = calendar_id(account_id, c.external_id)
                keep.add(cid)
                execute("INSERT INTO calendars (id, account_id, external_id, name, color, position) "
                        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET name = excluded.name, "
                        "color = excluded.color, position = excluded.position, removed_at = NULL",
                        (cid, account_id, c.external_id, c.name, c.color, position))
            for row in execute("SELECT id FROM calendars WHERE account_id = ? AND removed_at IS NULL", (account_id,)):
                if row["id"] not in keep:
                    execute("UPDATE calendars SET removed_at = ? WHERE id = ?", (now, row["id"]))
        self._transaction(op)

    def calendars(self) -> list[dict[str, Any]]:
        return self._fetch(
            "SELECT c.*, a.name AS account_name, a.provider FROM calendars c JOIN accounts a ON a.id = c.account_id "
            "WHERE c.removed_at IS NULL ORDER BY c.account_id, c.position, c.id")

    def calendar_failed(self, cid: str, now: float, error: str) -> None:
        self._fetch("UPDATE calendars SET last_attempt_at = ?, error = ? WHERE id = ?", (now, error, cid))

    # --- occurrences ------------------------------------------------------------------------

    def apply(self, cid: str, fetched: Fetched, window: Window, tz: ZoneInfo, now: float) -> dict[str, int]:
        """Make the calendar's occurrences match a complete fetch of the window.

        An occurrence missing from it is marked deleted, unless it lies outside the window (history,
        or not fetched), or the fetch was incomplete.
        """
        wanted: dict[str, Occurrence] = {o.key: o for o in fetched.occurrences}

        def op(execute: Execute) -> dict[str, int]:
            stats = {"created": 0, "updated": 0, "unchanged": 0, "deleted": 0, "held": 0}
            have = {r["key"]: r for r in execute(
                "SELECT id, key, digest, start_at, end_at, min_start, max_end, deleted_at FROM occurrences "
                "WHERE calendar_id = ?", (cid,))}
            for key, o in wanted.items():
                row, digest = have.get(key), o.digest()
                start, end = o.epochs(tz)
                if row and row["digest"] == digest and row["start_at"] == start and row["deleted_at"] is None:
                    stats["unchanged"] += 1
                    continue
                stats["updated" if row else "created"] += 1
                # How far the occurrence has ever reached: a client that saw it somewhere in
                # that range still has to hear about it (caldav.py).
                low = min(start, row["min_start"]) if row else start
                high = max(end, row["max_end"]) if row else end
                execute(_UPSERT, (
                    occurrence_id(cid, key), cid, key, o.uid, o.title, start, end,
                    o.start.isoformat() if o.all_day else None, o.end.isoformat() if o.all_day else None,
                    o.location, o.description, o.url, o.meeting_url, o.organizer, o.status, int(o.busy), o.response,
                    digest, low, high, now, None))

            inside = [r for r in have.values() if r["deleted_at"] is None
                      and r["end_at"] > window.start.timestamp() + EDGE_S
                      and r["start_at"] < window.end.timestamp() - EDGE_S]
            gone = [] if fetched.problems else [r for r in inside if r["key"] not in wanted]
            suspicious = len(gone) > HOLD_ABOVE and len(gone) * 2 > len(inside)
            held = execute("SELECT held_deletions FROM calendars WHERE id = ?", (cid,))[0]["held_deletions"]
            if suspicious and not held:
                stats["held"] = len(gone)
            else:
                stats["deleted"] = len(gone)
                for r in gone:
                    execute("UPDATE occurrences SET deleted_at = ?, updated_at = ? WHERE id = ?", (now, now, r["id"]))

            warnings = []
            if fetched.problems:
                warnings.append(f"{len(fetched.problems)} event(s) could not be read, so nothing is deleted: "
                                f"{fetched.problems[0]}")
            if stats["held"]:
                warnings.append(f"{stats['held']} events disappeared at once; they are kept until the next sync agrees")
            execute("UPDATE calendars SET last_attempt_at = ?, last_success_at = ?, error = NULL, warning = ?, "
                    "held_deletions = ? WHERE id = ?", (now, now, "; ".join(warnings) or None, stats["held"], cid))
            return stats

        return self._transaction(op)

    def prune(self, before: float) -> None:
        """Forget deleted occurrences no client's window reaches any more."""
        self._fetch("DELETE FROM occurrences WHERE deleted_at IS NOT NULL AND max_end < ?", (before,))

    _VISIBLE = ("SELECT o.* FROM occurrences o JOIN calendars c ON c.id = o.calendar_id "
                "JOIN accounts a ON a.id = c.account_id WHERE c.removed_at IS NULL")

    def events(self, start: float, end: float) -> list[dict[str, Any]]:
        """Live occurrences overlapping [start, end); one without duration counts at its start."""
        return self._fetch(
            f"{self._VISIBLE} AND o.deleted_at IS NULL AND o.start_at < ? "
            "AND (o.end_at > ? OR (o.end_at = o.start_at AND o.start_at >= ?)) ORDER BY o.start_at, o.end_at, o.id",
            (end, start, start))

    def event(self, oid: str) -> dict[str, Any] | None:
        rows = self._fetch(f"{self._VISIBLE} AND o.id = ?", (oid,))
        return rows[0] if rows else None

    def copies(self, uid: str, start: float) -> list[dict[str, Any]]:
        """Live occurrences of one meeting, in any calendar."""
        if not uid:
            return []
        return self._fetch(f"{self._VISIBLE} AND o.deleted_at IS NULL AND o.uid = ? AND o.start_at = ?", (uid, start))

    def history(self, cid: str, start: float | None = None, end: float | None = None) -> list[dict[str, Any]]:
        """Occurrences of one calendar, deleted ones included, that are or ever were in [start, end)."""
        sql, params = f"{self._VISIBLE} AND o.calendar_id = ?", [cid]
        if start is not None:
            sql, params = sql + " AND o.max_end >= ?", [*params, start]
        if end is not None:
            sql, params = sql + " AND o.min_start < ?", [*params, end]
        return self._fetch(sql + " ORDER BY o.start_at, o.id", params)
