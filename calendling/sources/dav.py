"""CalDAV, which is iCloud's only calendar API. Recurring events are expanded here.

A small client on httpx (HTTP/1.1): the caldav package negotiates HTTP/3 with iCloud, and those
connections drop often.
"""

from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import httpx
import icalendar
import recurring_ical_events

from ..config import Account
from ..model import Fetched, Occurrence, SourceCalendar, Window, find_meeting_url, normalize_uid
from .base import LoginError, ProviderError, Source, pick, plain, request

ICLOUD = "https://caldav.icloud.com/"
NS = {"D": "DAV:", "C": "urn:ietf:params:xml:ns:caldav", "A": "http://apple.com/ns/ical/"}
_HEAD = '<?xml version="1.0" encoding="utf-8"?>'
_XMLNS = 'xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav" xmlns:A="http://apple.com/ns/ical/"'
RESPONSES = {"ACCEPTED": "accepted", "DECLINED": "declined", "TENTATIVE": "tentative", "NEEDS-ACTION": "needsAction"}


class DavSource(Source):
    def __init__(self, account: Account, client: httpx.AsyncClient, tz: ZoneInfo):
        self.account = account
        self.client = client
        self.tz = tz
        self.url = account.secrets.get("url") or ICLOUD
        self._auth = httpx.BasicAuth(account.secrets["username"], account.secrets["app_password"])
        self.emails = {e.lower() for e in (*account.emails, account.secrets["username"]) if "@" in e}

    def _trusted(self, url: str) -> bool:
        """Whether the password may go there: the configured host, or a sibling of it (iCloud sends
        clients on to p12-caldav.icloud.com), over the same scheme."""
        base, target = httpx.URL(self.url), httpx.URL(url)
        if target.scheme != base.scheme:
            return False
        if target.host == base.host:
            return target.port == base.port
        domain = ".".join(base.host.split(".")[-2:])
        return domain == "icloud.com" and target.host.endswith("." + domain)

    async def _dav(self, method: str, url: str, body: str, depth: str, what: str) -> tuple[str, ET.Element]:
        for _ in range(5):
            if not self._trusted(url):
                raise ProviderError(f"{what}: the server points to another host")
            response = await request(self.client, method, url, content=_HEAD + body, auth=self._auth,
                                     headers={"Depth": depth, "Content-Type": "application/xml; charset=utf-8"},
                                     follow_redirects=False)
            if response.status_code not in (301, 302, 307, 308):
                break
            url = urljoin(url, response.headers.get("Location", ""))
        if response.status_code == 401:
            raise LoginError(f"{what}: the username or app password was refused", 401)
        if response.status_code != 207:
            raise ProviderError(f"{what}: HTTP {response.status_code}", response.status_code)
        try:
            return url, ET.fromstring(response.content)
        except ET.ParseError as e:
            raise ProviderError(f"{what}: unreadable answer: {e}") from e

    async def _href(self, url: str, prop: str, what: str) -> str:
        at, tree = await self._dav("PROPFIND", url, f"<D:propfind {_XMLNS}><D:prop><{prop}/></D:prop></D:propfind>",
                                   "0", what)
        href = tree.findtext(f".//{prop}/D:href", None, NS)
        if not href:
            raise ProviderError(f"{what}: the server did not say")
        return urljoin(at, href)

    async def calendars(self) -> list[SourceCalendar]:
        principal = await self._href(self.url, "D:current-user-principal", "finding the account")
        home = await self._href(principal, "C:calendar-home-set", "finding the calendars")
        at, tree = await self._dav(
            "PROPFIND", home, f"<D:propfind {_XMLNS}><D:prop><D:displayname/><D:resourcetype/><A:calendar-color/>"
            "<C:supported-calendar-component-set/></D:prop></D:propfind>", "1", "calendar list")
        found = []
        for r in tree.findall("D:response", NS):
            if r.find(".//D:resourcetype/C:calendar", NS) is None:
                continue
            components = {c.get("name", "").upper() for c in r.findall(".//C:supported-calendar-component-set/C:comp", NS)}
            if components and "VEVENT" not in components:
                continue  # a reminder list
            href = urljoin(at, r.findtext("D:href", "", NS).strip())
            color = (r.findtext(".//A:calendar-color", "", NS) or "").strip()[:7] or None  # #RRGGBBAA
            found.append(SourceCalendar(href, (r.findtext(".//D:displayname", "", NS) or "").strip() or "Calendar", color))
        return pick(self.account.calendars, found) if self.account.calendars else found

    async def fetch(self, calendar: SourceCalendar, window: Window) -> Fetched:
        span = " ".join(f'{name}="{at.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}"'
                        for name, at in (("start", window.start), ("end", window.end)))
        _, tree = await self._dav(
            "REPORT", calendar.external_id,
            f"<C:calendar-query {_XMLNS}><D:prop><C:calendar-data/></D:prop><C:filter><C:comp-filter name=\"VCALENDAR\">"
            f"<C:comp-filter name=\"VEVENT\"><C:time-range {span}/></C:comp-filter></C:comp-filter></C:filter>"
            "</C:calendar-query>", "1", calendar.name)
        # Expanding years of weekly meetings takes a while; keep the server answering meanwhile.
        return await asyncio.to_thread(self._expand_all, tree, window)

    def _expand_all(self, tree: ET.Element, window: Window) -> Fetched:
        out = Fetched()
        for r in tree.findall("D:response", NS):
            data = r.findtext(".//C:calendar-data", None, NS)
            if not data:
                # In the answer to this query every object has its data, so one without was not readable.
                out.problems.append(f"{r.findtext('D:href', '', NS)}: no data")
                continue
            try:
                out.occurrences += expand(data, window, self.tz, self.emails)
            except Exception as e:  # whatever a malformed event makes the libraries raise
                out.problems.append(f"{r.findtext('D:href', '', NS)}: {type(e).__name__}: {e}")
        return out


def expand(data: str, window: Window, tz: ZoneInfo, emails: set[str] = frozenset()) -> list[Occurrence]:
    """The occurrences of one calendar object in the window, with its exceptions applied."""
    calendar = icalendar.Calendar.from_ical(data)
    events = list(calendar.walk("VEVENT"))
    recurring = {str(e.get("UID", "")) for e in events if any(k in e for k in ("RRULE", "RDATE", "RECURRENCE-ID"))}
    out = []
    for event in recurring_ical_events.of(calendar, components=["VEVENT"]).between(window.start, window.end):
        if str(event.get("STATUS", "")).upper() == "CANCELLED":
            continue
        start = event.decoded("DTSTART")
        if "DTEND" in event:
            end = event.decoded("DTEND")
        elif "DURATION" in event:
            end = start + event.decoded("DURATION")
        else:
            end = start if isinstance(start, datetime) else start + timedelta(days=1)
        if isinstance(start, datetime):
            start, end = _aware(start, tz), _aware(end, tz)
            end = max(end, start)
        else:
            end = max(end, start + timedelta(days=1))
        uid = str(event.get("UID", ""))
        # An occurrence of a series is known by where the series put it, not where it was moved.
        original = event["RECURRENCE-ID"].dt if "RECURRENCE-ID" in event else start
        key = f"{uid}/{_stamp(original, tz)}" if uid in recurring else uid
        location, description = str(event.get("LOCATION", "")), plain(str(event.get("DESCRIPTION", "")))
        out.append(Occurrence(
            key=key or f"{event.get('SUMMARY', '')}/{_stamp(start, tz)}",
            uid=normalize_uid(uid),
            title=str(event.get("SUMMARY", "")).strip() or "(no title)",
            start=start, end=end, location=location, description=description,
            url=_web(str(event.get("URL", ""))),
            meeting_url=find_meeting_url(str(event.get("URL", "")), str(event.get("X-GOOGLE-CONFERENCE", "")),
                                         location, description),
            organizer=_organizer(event),
            status="tentative" if str(event.get("STATUS", "")).upper() == "TENTATIVE" else "confirmed",
            busy=str(event.get("TRANSP", "")).upper() != "TRANSPARENT",
            response=_response(event, emails),
        ))
    return out


def _web(url: str) -> str:
    return url if url.startswith(("https://", "http://")) else ""


def _aware(value: date | datetime, tz: ZoneInfo) -> datetime:
    if not isinstance(value, datetime):
        value = datetime(value.year, value.month, value.day)
    return value if value.tzinfo else value.replace(tzinfo=tz)  # floating: the user's zone


def _stamp(value: date | datetime, tz: ZoneInfo) -> str:
    if not isinstance(value, datetime):
        return value.isoformat()
    return _aware(value, tz).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _many(value) -> list:
    return [] if value is None else value if isinstance(value, list) else [value]


def _address(value) -> str:
    return str(value).lower().removeprefix("mailto:")


def _organizer(event) -> str:
    value = event.get("ORGANIZER")
    return "" if value is None else str(value.params.get("CN", "")) or _address(value)


def _response(event, emails: set[str]) -> str:
    for attendee in _many(event.get("ATTENDEE")):
        if {_address(attendee), str(attendee.params.get("EMAIL", "")).lower()} & emails:
            return RESPONSES.get(str(attendee.params.get("PARTSTAT", "NEEDS-ACTION")).upper(), "")
    if event.get("ORGANIZER") is not None and _address(event["ORGANIZER"]) in emails:
        return "accepted"
    return ""
