"""What every source is turned into: calendars and single occurrences.

Recurring events are expanded at the source (Google, Graph) or here (CalDAV), so every consumer gets
plain events with a start and an end. An occurrence keeps its key when it is moved.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class SourceCalendar:
    external_id: str
    name: str
    color: str | None = None


@dataclass(frozen=True)
class Occurrence:
    key: str  # unique within its calendar, stable when the occurrence moves
    uid: str  # the meeting's UID, the same in every calendar holding a copy; "" if unknown
    title: str
    start: date | datetime  # a date for all-day events, else an aware datetime
    end: date | datetime  # exclusive
    location: str = ""
    description: str = ""
    url: str = ""  # the event in its provider's own UI
    meeting_url: str = ""
    organizer: str = ""
    status: str = "confirmed"  # confirmed | tentative
    busy: bool = True
    response: str = ""  # the user's answer: accepted | declined | tentative | needsAction | "" (no invitation)

    @property
    def all_day(self) -> bool:
        return not isinstance(self.start, datetime)

    def epochs(self, tz: ZoneInfo) -> tuple[float, float]:
        """Start and end as epoch seconds; an all-day event runs from midnight to midnight in tz."""
        if self.all_day:
            return _midnight(self.start, tz), _midnight(self.end, tz)
        return self.start.timestamp(), self.end.timestamp()

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), default=_json, sort_keys=True).encode()).hexdigest()[:24]


def _json(value) -> str:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return value.isoformat()


def _midnight(day: date, tz: ZoneInfo) -> float:
    return datetime.combine(day, time(), tz).timestamp()


@dataclass
class Fetched:
    """One calendar's occurrences. Problems are events that could not be read: what they would have
    produced is missing, so their absence must not count as a deletion."""

    occurrences: list[Occurrence] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime

    @classmethod
    def around(cls, now: datetime, past_days: int, future_days: int) -> Window:
        today = now.date()
        return cls(datetime.combine(today - timedelta(days=past_days), time(), now.tzinfo),
                   datetime.combine(today + timedelta(days=future_days + 1), time(), now.tzinfo))


def calendar_id(account_id: str, external_id: str) -> str:
    """Stable and safe in a URL. Provider IDs are long, and often e-mail addresses."""
    return f"{account_id}-{hashlib.sha256(external_id.encode()).hexdigest()[:8]}"


def occurrence_id(calendar: str, key: str) -> str:
    return hashlib.sha256(f"{calendar}\0{key}".encode()).hexdigest()[:24]


# The GUID every Outlook global object ID starts with, then the occurrence's date (4 bytes).
_GOID = "040000008200E00074C5B7101A82E008"
_VCAL = b"vCal-Uid\x01\x00\x00\x00"


def normalize_uid(uid: str) -> str:
    """One form for a UID that Graph and iCalendar write differently.

    Graph's iCalUId is an Outlook global object ID in hex. It carries the occurrence's date, which
    the UID in the invitation has zeroed, and for a meeting made elsewhere it wraps the original UID.
    """
    hexed = uid.upper()
    if not hexed.startswith(_GOID) or not re.fullmatch(r"(?:[0-9A-F]{2})+", hexed):
        return uid
    data = bytes.fromhex(hexed)
    if (at := data.find(_VCAL)) >= 0:
        original = data[at + len(_VCAL):].rstrip(b"\x00")
        try:
            return original.decode()
        except UnicodeDecodeError:
            return uid
    return hexed[:32] + "00000000" + hexed[40:]


_MEETING = re.compile(
    r"https://(?:[\w-]+\.)*(?:zoom\.us/(?:j|my|w)/|teams\.microsoft\.com/(?:l/meetup-join|meet)/|teams\.live\.com/meet/"
    r"|meet\.google\.com/|webex\.com/(?:meet|join|[\w-]+/j\.php))[^\s<>\"'\\)\]]*")


def find_meeting_url(*texts: str) -> str:
    for text in texts:
        if found := _MEETING.search(text or ""):
            return found.group(0)
    return ""
