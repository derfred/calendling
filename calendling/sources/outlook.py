"""Microsoft Graph, for Outlook.com and Microsoft 365. calendarView expands recurring events."""

from __future__ import annotations

from datetime import date, timedelta, timezone
from typing import Callable

import httpx

from ..config import Account
from ..model import Fetched, Occurrence, SourceCalendar, Window, find_meeting_url, normalize_uid
from .base import LoginError, ProviderError, Source, get_json, parse_time, pick, plain, refresh

API = "https://graph.microsoft.com/v1.0/me"
LOGIN = "https://login.microsoftonline.com"
FIELDS = ("id,iCalUId,subject,start,end,isAllDay,isCancelled,isOrganizer,showAs,responseStatus,location,webLink,body,"
          "onlineMeeting,organizer,type")
RESPONSES = {"accepted": "accepted", "organizer": "accepted", "declined": "declined",
             "tentativelyAccepted": "tentative", "notResponded": "needsAction"}


class OutlookSource(Source):
    def __init__(self, account: Account, client: httpx.AsyncClient,
                 load_token: Callable[[], str | None], save_token: Callable[[str], None]):
        self.account = account
        self.client = client
        self._load_token = load_token
        self._save_token = save_token
        self._headers: dict[str, str] | None = None

    async def _auth(self) -> dict[str, str]:
        if self._headers is None:
            stored, configured = self._load_token(), self.account.secrets["refresh_token"]
            try:
                access = await self._login(stored or configured)
            except LoginError:
                # The stored one went stale, e.g. the database was restored from a backup.
                if not stored or stored == configured:
                    raise
                access = await self._login(configured)
            self._headers = {
                "Authorization": f"Bearer {access}",
                # UTC: otherwise Graph names zones the Windows way.
                "Prefer": 'outlook.timezone="UTC", outlook.body-content-type="text", IdType="ImmutableId"',
            }
        return self._headers

    async def _login(self, refresh_token: str) -> str:
        s = self.account.secrets
        form = {"grant_type": "refresh_token", "client_id": s["client_id"], "refresh_token": refresh_token,
                "scope": "offline_access Calendars.Read"}
        if s.get("client_secret"):
            form["client_secret"] = s["client_secret"]
        body = await refresh(self.client, f"{LOGIN}/{s.get('tenant') or 'consumers'}/oauth2/v2.0/token", form)
        # Microsoft sends a new refresh token each time, and an old one stops working after 90 days.
        if (new := body.get("refresh_token")) and new != refresh_token:
            self._save_token(new)
        return body["access_token"]

    async def _pages(self, url: str, what: str, params: dict | None):
        headers = await self._auth()
        while url:
            body = await get_json(self.client, url, what, params=params, headers=headers)
            for item in body.get("value", []):
                yield item
            url, params = body.get("@odata.nextLink", ""), None  # the link carries the query
            # It also decides where the access token goes.
            if url and httpx.URL(url).host != httpx.URL(API).host:
                raise ProviderError(f"{what}: next page is on another host")

    async def calendars(self) -> list[SourceCalendar]:
        found = [SourceCalendar(c["id"], c.get("name") or "Calendar", c.get("hexColor") or None)
                 async for c in self._pages(f"{API}/calendars", "calendar list", {"$top": 100})]
        return pick(self.account.calendars, found) if self.account.calendars else found

    async def fetch(self, calendar: SourceCalendar, window: Window) -> Fetched:
        out = Fetched()
        params = {"startDateTime": window.start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "endDateTime": window.end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "$select": FIELDS, "$top": 200}
        async for item in self._pages(f"{API}/calendars/{calendar.external_id}/calendarView", calendar.name, params):
            try:
                if occurrence := parse(item):
                    out.occurrences.append(occurrence)
            except (KeyError, ValueError, TypeError) as e:
                out.problems.append(f"{item.get('subject')}: {type(e).__name__}: {e}")
        return out


def parse(item: dict) -> Occurrence | None:
    if item.get("isCancelled"):
        return None
    start, end = item["start"], item["end"]
    if item.get("isAllDay"):
        s, e = date.fromisoformat(start["dateTime"][:10]), date.fromisoformat(end["dateTime"][:10])
        e = max(e, s + timedelta(days=1))
    else:
        s = parse_time(start["dateTime"], start.get("timeZone"))
        e = max(parse_time(end["dateTime"], end.get("timeZone")), s)
    location = (item.get("location") or {}).get("displayName") or ""
    description = plain((item.get("body") or {}).get("content", ""))
    organizer = (item.get("organizer") or {}).get("emailAddress") or {}
    show = item.get("showAs", "busy")
    return Occurrence(
        key=item["id"],
        uid=normalize_uid(item.get("iCalUId") or ""),
        title=(item.get("subject") or "").strip() or "(no title)",
        start=s, end=e, location=location, description=description,
        url=item.get("webLink") or "",
        meeting_url=(item.get("onlineMeeting") or {}).get("joinUrl") or find_meeting_url(location, description),
        organizer=organizer.get("name") or organizer.get("address") or "",
        status="tentative" if show == "tentative" else "confirmed",
        busy=show not in ("free", "workingElsewhere"),
        response=RESPONSES.get((item.get("responseStatus") or {}).get("response", ""), ""),
    )
