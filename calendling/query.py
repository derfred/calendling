"""What the API and the MCP tools answer."""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock
from typing import Any

from .config import Settings
from .store import Store
from .sync import Syncer

MAX_RANGE_DAYS = 400
DESCRIPTION_CHARS = 300

# The copy of a meeting to show: the one the user answered.
_RANK = {"accepted": 0, "tentative": 1, "": 2, "needsAction": 3, "declined": 4}


class BadRequest(ValueError):
    """The question cannot be answered as asked."""


class NotFound(LookupError):
    pass


class Calendar:
    def __init__(self, settings: Settings, store: Store, syncer: Syncer):
        self.settings = settings
        self.store = store
        self.syncer = syncer
        self.tz = settings.tz

    # --- ranges -----------------------------------------------------------------------------

    def moment(self, value: str, end: bool = False) -> datetime:
        """A date or a date-time in the user's zone. A bare date as an end includes that day."""
        value = value.strip()
        try:
            if len(value) == 10:
                day = date.fromisoformat(value)
                return datetime.combine(day + timedelta(days=1) if end else day, clock(), self.tz)
            parsed = datetime.fromisoformat(value)
        except (ValueError, OverflowError):
            raise BadRequest(f"not a date or date-time: {value!r} (use 2026-11-29 or 2026-11-29T14:00)") from None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=self.tz)

    def span(self, start: str | None, end: str | None, days: int = 7) -> tuple[datetime, datetime]:
        if start:
            first = self.moment(start)
        else:
            first = datetime.combine(datetime.now(self.tz).date(), clock(), self.tz)
        last = self.moment(end, end=True) if end else datetime.combine(
            first.astimezone(self.tz).date() + timedelta(days=days), clock(), self.tz)
        if last <= first:
            raise BadRequest("the end must be after the start")
        if last - first > timedelta(days=MAX_RANGE_DAYS):
            raise BadRequest(f"at most {MAX_RANGE_DAYS} days at a time")
        return first, last

    # --- events -----------------------------------------------------------------------------

    def events(self, start: str | None = None, end: str | None = None, calendar: str | None = None,
               query: str | None = None, include_declined: bool = False, merge: bool = True,
               full: bool = True, days: int = 7) -> dict[str, Any]:
        first, last = self.span(start, end, days)
        calendars = self._calendars()
        wanted = self._match(calendars, calendar)
        rows = [r for r in self.store.events(first.timestamp(), last.timestamp()) if r["calendar_id"] in wanted]
        groups = _group(rows) if merge else [[r] for r in rows]
        if not include_declined:
            groups = [g for g in groups if not _declined(g)]
        if query:
            words = query.lower().split()
            groups = [g for g in groups if any(_matches(r, words) for r in g)]
        return {
            "from": self._iso(first.timestamp()), "to": self._iso(last.timestamp()), "timezone": self.settings.timezone,
            "events": [self._event(g, calendars, full) for g in groups],
            **self._freshness(wanted.values()),
        }

    def event(self, oid: str) -> dict[str, Any]:
        row = self.store.event(oid)
        if row is None or row["deleted_at"] is not None:
            raise NotFound(f"no event {oid}")
        calendars = self._calendars()
        others = [r for r in self.store.copies(row["uid"], row["start_at"]) if r["id"] != oid]
        return {**self._event([row, *others], calendars, True), **self._freshness(calendars.values())}

    def free_busy(self, start: str | None = None, end: str | None = None, calendar: str | None = None,
                  day_start: str = "09:00", day_end: str = "18:00", min_minutes: int = 30) -> dict[str, Any]:
        """When the user is busy, merged across calendars, and what is left of each day between
        day_start and day_end."""
        first, last = self.span(start, end)
        try:
            opens, closes = clock.fromisoformat(day_start), clock.fromisoformat(day_end)
        except ValueError:
            raise BadRequest("day_start and day_end must be times, like 09:00") from None
        if opens.tzinfo or closes.tzinfo or closes <= opens:
            raise BadRequest("day_end must be after day_start, both without a zone")
        calendars = self._calendars()
        wanted = self._match(calendars, calendar)
        rows = [r for r in self.store.events(first.timestamp(), last.timestamp()) if r["calendar_id"] in wanted]
        busy: list[list[float]] = []
        for group in _group(rows):
            if _declined(group) or not any(r["busy"] and r["response"] != "declined" for r in group):
                continue
            s, e = max(group[0]["start_at"], first.timestamp()), min(group[0]["end_at"], last.timestamp())
            if e <= s:
                continue
            if busy and s <= busy[-1][1]:
                busy[-1][1] = max(busy[-1][1], e)
            else:
                busy.append([s, e])

        free = []
        day = first.astimezone(self.tz).date()
        while (begin := datetime.combine(day, opens, self.tz)) < last:
            at = max(begin.timestamp(), first.timestamp())
            until = min(datetime.combine(day, closes, self.tz).timestamp(), last.timestamp())
            for s, e in [*busy, [until, until]]:
                gap = min(s, until)
                if gap - at >= min_minutes * 60 and gap > at:
                    free.append({"start": self._iso(at), "end": self._iso(gap)})
                at = max(at, e)
            day += timedelta(days=1)
        return {
            "from": self._iso(first.timestamp()), "to": self._iso(last.timestamp()), "timezone": self.settings.timezone,
            "busy": [{"start": self._iso(s), "end": self._iso(e)} for s, e in busy], "free": free,
            **self._freshness(wanted.values()),
        }

    # --- sources ----------------------------------------------------------------------------

    def calendars(self) -> list[dict[str, Any]]:
        now = time.time()
        return [{
            "id": c["id"], "name": c["name"], "account": c["account_name"], "account_id": c["account_id"], "provider": c["provider"],
            "color": c["color"], "last_success": self._iso(c["last_success_at"]), "stale": self._stale(c, now),
            **({"error": c["error"]} if c["error"] else {}), **({"warning": c["warning"]} if c["warning"] else {}),
        } for c in self._calendars().values()]

    def status(self) -> dict[str, Any]:
        """Whether what is served is current, and why not."""
        now = time.time()
        calendars = self.calendars()
        accounts = [{
            "id": a["id"], "name": a["name"], "provider": a["provider"], "error": a["error"],
            "last_attempt": self._iso(a["last_attempt_at"]), "last_success": self._iso(a["last_success_at"]),
            "stale": _old(a["last_success_at"], now, self.settings.stale_after_s),
            "calendars": [c for c in calendars if c["account_id"] == a["id"]],
        } for a in self.store.accounts()]
        return {
            "ok": not self.syncer.config_error and bool(accounts) and not any(a["stale"] for a in accounts)
            and not any(c["stale"] for c in calendars),
            "syncing": self.syncer.running,
            **({"error": self.syncer.config_error} if self.syncer.config_error else {}),
            "accounts": accounts,
        }

    # --- pieces -----------------------------------------------------------------------------

    def _calendars(self) -> dict[str, dict[str, Any]]:
        return {c["id"]: c for c in self.store.calendars()}

    def _match(self, calendars: dict[str, dict[str, Any]], wanted: str | None) -> dict[str, dict[str, Any]]:
        if not wanted:
            return calendars
        name = wanted.strip().lower()
        found = {i: c for i, c in calendars.items()
                 if name in (i.lower(), c["name"].lower(), c["account_id"].lower(), c["account_name"].lower())}
        if not found:
            raise NotFound(f"no calendar or account {wanted!r}; there are: "
                           + (", ".join(f"{c['name']} ({c['account_name']})" for c in calendars.values()) or "none"))
        return found

    def _stale(self, c: dict[str, Any], now: float) -> bool:
        return _old(c["last_success_at"], now, self.settings.stale_after_s)

    def _freshness(self, calendars) -> dict[str, Any]:
        """In every answer: an event missing from a stale calendar proves nothing."""
        now, calendars = time.time(), list(calendars)
        stale = [f"{c['name']} ({c['account_name']})" for c in calendars if self._stale(c, now)]
        # Configured, but never read far enough to know its calendars.
        unread = {a["id"]: a["name"] for a in self.store.accounts()}
        for c in self._calendars().values():
            unread.pop(c["account_id"], None)
        oldest = min((c["last_success_at"] or 0.0 for c in calendars), default=None)
        out: dict[str, Any] = {"as_of": self._iso(oldest or None)}
        if stale or unread:
            out["stale"] = stale + sorted(unread.values())
        if self.syncer.config_error:
            out["error"] = self.syncer.config_error
        return out

    def _iso(self, at: float | None) -> str | None:
        return None if at is None else datetime.fromtimestamp(at, timezone.utc).astimezone(self.tz).isoformat(
            timespec="seconds")

    def _event(self, group: list[dict[str, Any]], calendars: dict[str, dict[str, Any]], full: bool) -> dict[str, Any]:
        row = group[0]
        all_day = row["start_date"] is not None
        out: dict[str, Any] = {
            "id": row["id"], "title": row["title"],
            # All-day: dates, the end exclusive.
            "start": row["start_date"] if all_day else self._iso(row["start_at"]),
            "end": row["end_date"] if all_day else self._iso(row["end_at"]),
            "all_day": all_day,
            "calendar": calendars[row["calendar_id"]]["name"], "calendar_id": row["calendar_id"],
            "busy": any(r["busy"] for r in group),
        }
        if row["status"] == "tentative":
            out["tentative"] = True
        for key in ("response", "location", "meeting_url", "organizer", "url"):
            if row[key]:
                out[key] = row[key]
        if text := row["description"]:
            cut = not full and len(text) > DESCRIPTION_CHARS
            out["description"] = text[:DESCRIPTION_CHARS].rstrip() + "…" if cut else text
        if others := [calendars[r["calendar_id"]]["name"] for r in group[1:] if r["calendar_id"] in calendars]:
            out["also_in"] = others
        return out


def _old(at: float | None, now: float, limit: float) -> bool:
    return at is None or now - at > limit


def _declined(group: list[dict[str, Any]]) -> bool:
    """Declining in one calendar settles it for copies that were never answered, e.g. a shared one."""
    answers = {r["response"] for r in group}
    return "declined" in answers and not answers & {"accepted", "tentative"}


def _matches(row: dict[str, Any], words: list[str]) -> bool:
    text = " ".join((row["title"], row["location"], row["organizer"], row["description"])).lower()
    return all(w in text for w in words)


def _group(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Copies of the same meeting, best first, in the order of the rows. Only copies in different
    calendars: two events of one calendar are two events."""
    groups: list[list[dict[str, Any]]] = []
    by_meeting: dict[tuple, list[list[dict[str, Any]]]] = {}
    for row in rows:
        candidates = by_meeting.setdefault((row["uid"], row["start_at"], row["end_at"]), []) if row["uid"] else []
        for group in candidates:
            if all(r["calendar_id"] != row["calendar_id"] for r in group):
                group.append(row)
                break
        else:
            group = [row]
            groups.append(group)
            candidates.append(group)
    for group in groups:
        group.sort(key=lambda r: (_RANK.get(r["response"], 2), r["calendar_id"], r["id"]))
    return groups
