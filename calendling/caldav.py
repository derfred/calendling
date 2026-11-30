"""A read-only CalDAV server, made for AFFiNE's importer (checked against 0.27.4).

It serves one collection per source calendar, and each occurrence as its own object. That follows
from what the importer does (packages/backend/server/src/plugins/calendar/providers/caldav.ts):

- It ignores RRULE, so a series has to arrive expanded.
- It identifies an event by its URL, so an occurrence's URL outlives a move.
- It only ever runs calendar-query for a time range, and never notices what is missing from the
  answer. So a deleted occurrence stays in the answer as STATUS:CANCELLED, which does delete it, and
  an occurrence is in the answer for every range it was ever in, so that one moved out of the
  range is heard of.
- It reads DTEND but not DURATION, looks a TZID up as an IANA zone, and takes an all-day event's
  zone from calendar-timezone. So times are UTC, with a DTEND, and the collection names its zone.

Data is in CDATA and times are UTC, which other clients understand too, but this is not a general
server: deleted occurrences would show there as cancelled events.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote, unquote, urlsplit
from xml.sax.saxutils import escape

import icalendar
from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse, RedirectResponse, Response

from .config import Settings
from .store import Store

ROOT, PRINCIPAL, HOME = "/dav/", "/dav/principal/", "/dav/calendars/"
DAV, CAL, APPLE, CS = "DAV:", "urn:ietf:params:xml:ns:caldav", "http://apple.com/ns/ical/", "http://calendarserver.org/ns/"
PREFIXES = {DAV: "D", CAL: "C", APPLE: "A", CS: "S"}
XMLNS = " ".join(f'xmlns:{p}="{ns}"' for ns, p in PREFIXES.items())
READ = ["OPTIONS", "GET", "HEAD", "PROPFIND", "REPORT"]
WRITE = ["PUT", "DELETE", "POST", "PATCH", "MKCOL", "MKCALENDAR", "PROPPATCH", "MOVE", "COPY", "LOCK", "UNLOCK", "ACL"]
MAX_BODY = 1024 * 1024

Props = dict[str, Callable[[], str]]


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class CalDAV:
    def __init__(self, settings: Settings, store: Store):
        self.settings = settings
        self.store = store
        self._timezone: str | None = None

    def install(self, app: FastAPI) -> None:
        app.add_api_route("/dav", self.handle, methods=READ + WRITE, include_in_schema=False)
        app.add_api_route("/dav/{path:path}", self.handle, methods=READ + WRITE, include_in_schema=False)
        app.add_api_route("/.well-known/caldav", self.well_known, methods=READ, include_in_schema=False)

    async def well_known(self, request: Request) -> Response:
        # AFFiNE asks with GET, and on a 404 goes to the URL it was given.
        if request.method in ("GET", "HEAD"):
            return PlainTextResponse("CalDAV is at /dav/\n", 404)
        return RedirectResponse(ROOT, 301)

    async def handle(self, request: Request) -> Response:
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                return PlainTextResponse("too large\n", 413)
        try:
            return await run_in_threadpool(self._handle, request.method, request.url.path,
                                           request.headers.get("Depth", "0"), body)
        except Refused as e:
            return PlainTextResponse(f"{e}\n", e.status)

    def _handle(self, method: str, path: str, depth: str, body: bytes) -> Response:
        if method in WRITE:
            raise Refused(403, "calendling is read-only")
        if method == "OPTIONS":
            return Response(status_code=200, headers={"DAV": "1, calendar-access", "Allow": ", ".join(READ)})
        parts = [unquote(p) for p in path.removeprefix("/dav").strip("/").split("/") if p]
        if method in ("GET", "HEAD"):
            return self._get(parts)
        if method == "PROPFIND":
            return self._propfind(parts, depth, body)
        return self._report(parts, body)

    # --- resources --------------------------------------------------------------------------

    def _calendar(self, cid: str) -> dict[str, Any]:
        for c in self.store.calendars():
            if c["id"] == cid:
                return c
        raise Refused(404, "no such calendar")

    def _occurrence(self, cid: str, name: str) -> dict[str, Any]:
        row = self.store.event(name.removesuffix(".ics"))
        if row is None or row["calendar_id"] != cid or not _live(row):
            raise Refused(404, "no such event")
        return row

    def _root(self) -> Props:
        return {
            _q(DAV, "resourcetype"): lambda: "<D:collection/>",
            _q(DAV, "displayname"): lambda: "calendling",
            **self._shared(),
        }

    def _shared(self) -> Props:
        return {
            _q(DAV, "current-user-principal"): lambda: f"<D:href>{PRINCIPAL}</D:href>",
            _q(DAV, "principal-URL"): lambda: f"<D:href>{PRINCIPAL}</D:href>",
            _q(DAV, "owner"): lambda: f"<D:href>{PRINCIPAL}</D:href>",
            _q(CAL, "calendar-home-set"): lambda: f"<D:href>{HOME}</D:href>",
            _q(DAV, "current-user-privilege-set"): lambda: "<D:privilege><D:read/></D:privilege>",
        }

    def _collection(self, c: dict[str, Any]) -> Props:
        def ctag() -> str:
            rows = self.store.history(c["id"])
            return f"{len(rows)}-{max((r['updated_at'] for r in rows), default=0)}"

        props: Props = {
            **self._shared(),
            _q(DAV, "resourcetype"): lambda: "<D:collection/><C:calendar/>",
            _q(DAV, "displayname"): lambda: escape(f"{c['name']} ({c['account_name']})"),
            _q(CAL, "calendar-timezone"): lambda: _cdata(self._zone()),
            _q(CAL, "supported-calendar-component-set"): lambda: '<C:comp name="VEVENT"/>',
            _q(DAV, "supported-report-set"): lambda: "".join(
                f"<D:supported-report><D:report><C:{r}/></D:report></D:supported-report>"
                for r in ("calendar-query", "calendar-multiget")),
            _q(CS, "getctag"): ctag,
        }
        if c["color"]:
            props[_q(APPLE, "calendar-color")] = lambda: escape(c["color"])
        return props

    def _object(self, row: dict[str, Any]) -> Props:
        return {
            _q(DAV, "resourcetype"): lambda: "",
            _q(DAV, "getetag"): lambda: escape(_etag(row)),
            _q(DAV, "getcontenttype"): lambda: "text/calendar; charset=utf-8; component=VEVENT",
            _q(CAL, "calendar-data"): lambda: _cdata(to_ical(row)),
            _q(DAV, "current-user-privilege-set"): lambda: "<D:privilege><D:read/></D:privilege>",
        }

    def _zone(self) -> str:
        if self._timezone is None:
            calendar = icalendar.Calendar()
            calendar.add("prodid", "-//calendling//EN")
            calendar.add("version", "2.0")
            calendar.add_component(icalendar.Timezone.from_tzid(self.settings.timezone))
            self._timezone = calendar.to_ical().decode()
        return self._timezone

    # --- methods ----------------------------------------------------------------------------

    def _get(self, parts: list[str]) -> Response:
        if not parts:
            return PlainTextResponse("calendling: a read-only CalDAV server\n")
        if len(parts) == 3 and parts[0] == "calendars":
            row = self._occurrence(parts[1], parts[2])
            return Response(to_ical(row), media_type="text/calendar; charset=utf-8", headers={"ETag": _etag(row)})
        raise Refused(404, "nothing to read here")

    def _propfind(self, parts: list[str], depth: str, body: bytes) -> Response:
        wanted = _props(_xml(body)) if body.strip() else None
        found: list[tuple[str, Props]]
        if not parts:
            found = [(ROOT, self._root())]
        elif parts == ["principal"]:
            found = [(PRINCIPAL, {**self._root(), _q(DAV, "resourcetype"): lambda: "<D:collection/><D:principal/>"})]
        elif parts == ["calendars"]:
            found = [(HOME, self._root())]
            if depth != "0":
                found += [(_href(c["id"]), self._collection(c)) for c in self.store.calendars()]
        elif len(parts) == 2 and parts[0] == "calendars":
            found = [(_href(parts[1]), self._collection(self._calendar(parts[1])))]
            if depth != "0":
                found += [(_href(parts[1], r["id"]), self._object(r)) for r in self.store.history(parts[1]) if _live(r)]
        elif len(parts) == 3 and parts[0] == "calendars":
            self._calendar(parts[1])
            row = self._occurrence(parts[1], parts[2])
            found = [(_href(parts[1], row["id"]), self._object(row))]
        else:
            raise Refused(404, "no such resource")
        return _multistatus(_response(href, props, wanted) for href, props in found)

    def _report(self, parts: list[str], body: bytes) -> Response:
        if len(parts) != 2 or parts[0] != "calendars":
            raise Refused(403, "no reports here")
        self._calendar(parts[1])
        tree = _xml(body)
        wanted = _props(tree)
        if tree.tag == _q(CAL, "calendar-query"):
            rows = self.store.history(parts[1], *_time_range(tree))
            return _multistatus(_response(_href(parts[1], r["id"]), self._object(r), wanted) for r in rows)
        if tree.tag == _q(CAL, "calendar-multiget"):
            return _multistatus(self._one(parts[1], el.text or "", wanted) for el in tree.findall(_q(DAV, "href")))
        # sync-collection among them. AFFiNE answers a refusal with a full query, which it needs anyway.
        return Response(f'<?xml version="1.0" encoding="utf-8"?><D:error {XMLNS}><D:supported-report/></D:error>',
                        403, media_type="application/xml; charset=utf-8")

    def _one(self, cid: str, href: str, wanted: list[str] | None) -> str:
        parts = [unquote(p) for p in urlsplit(href.strip()).path.split("/") if p]
        try:
            if len(parts) != 4 or parts[:3] != ["dav", "calendars", cid]:
                raise Refused(404, "not in this calendar")
            row = self._occurrence(cid, parts[3])
        except Refused:
            return f"<D:response><D:href>{escape(href)}</D:href><D:status>HTTP/1.1 404 Not Found</D:status></D:response>"
        return _response(_href(cid, row["id"]), self._object(row), wanted)


def _q(ns: str, name: str) -> str:
    return f"{{{ns}}}{name}"


def _href(cid: str, oid: str | None = None) -> str:
    return f"{HOME}{quote(cid)}/" + (f"{oid}.ics" if oid else "")


def _live(row: dict[str, Any]) -> bool:
    return row["deleted_at"] is None and row["response"] != "declined"


def _etag(row: dict[str, Any]) -> str:
    return f'"{row["digest"]}{"" if _live(row) else "-gone"}"'


def _cdata(text: str) -> str:
    return "<![CDATA[" + text.replace("]]>", "]]]]><![CDATA[>") + "]]>"


def _xml(body: bytes) -> ET.Element:
    # No client declares entities, and refusing them is safer than limiting them.
    if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
        raise Refused(400, "no DTDs")
    try:
        return ET.fromstring(body)
    except (ET.ParseError, ValueError):
        raise Refused(400, "unreadable XML") from None


def _props(tree: ET.Element) -> list[str] | None:
    """The properties asked for; None for all of them."""
    prop = tree.find(_q(DAV, "prop"))
    return None if prop is None else [el.tag for el in prop]


def _time_range(tree: ET.Element) -> tuple[float | None, float | None]:
    el = tree.find(f".//{_q(CAL, 'time-range')}")
    out = []
    for name in ("start", "end"):
        value = el.get(name) if el is not None else None
        try:
            out.append(datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp() if value else None)
        except ValueError:
            raise Refused(400, f"bad time-range {name}") from None
    return out[0], out[1]


def _empty(tag: str) -> str:
    ns, name = tag[1:].split("}") if tag.startswith("{") else ("", tag)
    return f"<{PREFIXES[ns]}:{name}/>" if ns in PREFIXES else f'<x:{name} xmlns:x="{escape(ns, {chr(34): "&quot;"})}"/>'


def _response(href: str, props: Props, wanted: list[str] | None) -> str:
    # calendar-data only when asked for by name.
    names = [p for p in props if p != _q(CAL, "calendar-data")] if wanted is None else wanted
    have = "".join(f"<{(t := _empty(p)[1:-2])}>{props[p]()}</{t}>" for p in names if p in props)
    missing = "".join(_empty(p) for p in names if p not in props)
    return (f"<D:response><D:href>{escape(href)}</D:href>"
            + (f"<D:propstat><D:prop>{have}</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>" if have or not missing else "")
            + (f"<D:propstat><D:prop>{missing}</D:prop><D:status>HTTP/1.1 404 Not Found</D:status></D:propstat>" if missing else "")
            + "</D:response>")


def _multistatus(responses) -> Response:
    xml = f'<?xml version="1.0" encoding="utf-8"?>\n<D:multistatus {XMLNS}>{"".join(responses)}</D:multistatus>'
    return Response(_printable(xml), 207, media_type="application/xml; charset=utf-8")


def _printable(xml: str) -> str:
    """Without the control characters XML cannot hold; pasted descriptions have them."""
    return "".join(c for c in xml if c >= " " and c not in "￾￿" or c in "\n\r\t")


def to_ical(row: dict[str, Any]) -> str:
    event = icalendar.Event()
    event.add("uid", f"{row['id']}@calendling")
    stamp = datetime.fromtimestamp(row["updated_at"], timezone.utc).replace(microsecond=0)
    event.add("dtstamp", stamp)
    event.add("last-modified", stamp)
    event.add("summary", row["title"])
    if row["start_date"]:
        event.add("dtstart", datetime.fromisoformat(row["start_date"]).date())
        event.add("dtend", datetime.fromisoformat(row["end_date"]).date())
    else:
        event.add("dtstart", datetime.fromtimestamp(row["start_at"], timezone.utc).replace(microsecond=0))
        event.add("dtend", datetime.fromtimestamp(row["end_at"], timezone.utc).replace(microsecond=0))
    event.add("status", "CANCELLED" if not _live(row) else "TENTATIVE" if row["status"] == "tentative" else "CONFIRMED")
    event.add("transp", "OPAQUE" if row["busy"] else "TRANSPARENT")
    if row["location"]:
        event.add("location", row["location"])
    # AFFiNE keeps the description, but neither URL.
    extra = [u for u in (row["meeting_url"], row["url"]) if u and u not in row["description"]]
    if description := "\n".join(p for p in (row["description"], "\n".join(extra)) if p):
        event.add("description", description)
    if row["url"]:
        event.add("url", row["url"])
    calendar = icalendar.Calendar()
    calendar.add("prodid", "-//calendling//EN")
    calendar.add("version", "2.0")
    calendar.add_component(event)
    return calendar.to_ical().decode()
