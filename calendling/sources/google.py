"""Google Calendar API v3. Google expands recurring events, with their exceptions."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from urllib.parse import quote

import httpx

from ..config import Account
from ..model import Fetched, Occurrence, SourceCalendar, Window, find_meeting_url, normalize_uid
from .base import Source, get_json, oauth_access_token, parse_time, pick, plain

API = "https://www.googleapis.com/calendar/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"


class GoogleSource(Source):
    def __init__(self, account: Account, client: httpx.AsyncClient,
                 load_token: Callable[[], str | None] = lambda: None,
                 save_token: Callable[[str], None] = lambda token: None):
        self.account = account
        self.client = client
        self._load_token, self._save_token = load_token, save_token
        self._headers: dict[str, str] | None = None

    async def _auth(self) -> dict[str, str]:
        if self._headers is None:
            s = self.account.secrets
            access = await oauth_access_token(self.client, self.account, TOKEN_URL, {
                "grant_type": "refresh_token", "client_id": s["client_id"], "client_secret": s["client_secret"]},
                self._load_token, self._save_token)
            self._headers = {"Authorization": f"Bearer {access}"}
        return self._headers

    async def _pages(self, path: str, what: str, params: dict):
        headers = await self._auth()
        while True:
            body = await get_json(self.client, f"{API}{path}", what, params=params, headers=headers)
            for item in body.get("items", []):
                yield item
            if not body.get("nextPageToken"):
                return
            params = {**params, "pageToken": body["nextPageToken"]}

    async def calendars(self) -> list[SourceCalendar]:
        found, shown = [], []
        async for item in self._pages("/users/me/calendarList", "calendar list", {"maxResults": 250, "showHidden": "true"}):
            calendar = SourceCalendar(item["id"], item.get("summaryOverride") or item.get("summary") or item["id"],
                                      item.get("backgroundColor"))
            found.append(calendar)
            if item.get("selected") or item.get("primary"):
                shown.append(calendar)
        # Unless told otherwise, the calendars ticked in Google Calendar.
        return pick(self.account.calendars, found) if self.account.calendars else shown

    async def fetch(self, calendar: SourceCalendar, window: Window) -> Fetched:
        out = Fetched()
        params = {"singleEvents": "true", "timeMin": window.start.isoformat(), "timeMax": window.end.isoformat(),
                  "maxResults": 2500, "maxAttendees": 1}  # 1: only the user's own answer
        async for item in self._pages(f"/calendars/{quote(calendar.external_id, safe='')}/events", calendar.name, params):
            try:
                if occurrence := parse(item):
                    out.occurrences.append(occurrence)
            except (KeyError, ValueError, TypeError) as e:
                out.problems.append(f"{item.get('id')}: {type(e).__name__}: {e}")
        return out


def parse(item: dict) -> Occurrence | None:
    if item.get("status") == "cancelled" or item.get("eventType") == "workingLocation":
        return None
    start, end = item["start"], item.get("end") or item["start"]
    if "date" in start:
        s, e = date.fromisoformat(start["date"]), date.fromisoformat(end["date"])
        e = max(e, s + timedelta(days=1))
    else:
        s = parse_time(start["dateTime"], start.get("timeZone"))
        e = max(parse_time(end["dateTime"], end.get("timeZone")), s)
    meeting = item.get("hangoutLink", "")
    for entry in (item.get("conferenceData") or {}).get("entryPoints", []):
        if entry.get("entryPointType") == "video":
            meeting = entry.get("uri") or meeting
    location, description = item.get("location", ""), plain(item.get("description", ""))
    own = next((a for a in item.get("attendees", []) if a.get("self")), {})
    organizer = item.get("organizer") or {}
    return Occurrence(
        key=item["id"],
        uid=normalize_uid(item.get("iCalUID", "")),
        # Without access to the details, Google sends an event without a title.
        title=item.get("summary", "").strip() or ("Busy" if item.get("visibility") == "private" else "(no title)"),
        start=s, end=e, location=location, description=description,
        url=item.get("htmlLink", ""),
        meeting_url=meeting or find_meeting_url(location, description),
        organizer=organizer.get("displayName") or organizer.get("email", ""),
        status="tentative" if item.get("status") == "tentative" else "confirmed",
        busy=item.get("transparency") != "transparent",
        response=own.get("responseStatus", ""),
    )
