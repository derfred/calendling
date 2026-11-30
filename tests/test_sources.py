"""Each provider against canned answers."""

import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from calendling.config import Account
from calendling.model import SourceCalendar, Window, find_meeting_url, normalize_uid
from calendling.sources import LoginError, ProviderError, base
from calendling.sources import google, outlook
from calendling.sources.base import plain
from calendling.sources.dav import DavSource, expand
from calendling.sources.google import GoogleSource
from calendling.sources.outlook import OutlookSource
from conftest import TZ

W = Window(datetime(2026, 11, 1, tzinfo=TZ), datetime(2026, 12, 31, tzinfo=TZ))


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(base, "BACKOFF_S", 0)


def client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# --- google

GOOGLE = Account("g", "google", "g", {"client_id": "c", "client_secret": "s", "refresh_token": "r"})


async def test_google_pages_and_shown_calendars():
    def handler(request):
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        assert request.headers["Authorization"] == "Bearer t"
        if request.url.path.endswith("calendarList"):
            return httpx.Response(200, json={"items": [
                {"id": "me@x", "summary": "Me", "primary": True, "backgroundColor": "#123456"},
                {"id": "hidden", "summary": "Hidden"}]})
        assert "/calendars/me%40x/events" in str(request.url)
        assert request.url.params["singleEvents"] == "true"
        if "pageToken" not in request.url.params:
            return httpx.Response(200, json={"items": [item("a")], "nextPageToken": "p"})
        return httpx.Response(200, json={"items": [item("b"), {"id": "broken"}, {"id": "x", "status": "cancelled"}]})

    def item(i):
        return {"id": i, "iCalUID": "u", "summary": i, "start": {"dateTime": "2026-11-30T09:00:00+01:00"},
                "end": {"dateTime": "2026-11-30T10:00:00+01:00"}}

    source = GoogleSource(GOOGLE, client(handler))
    calendars = await source.calendars()
    assert calendars == [SourceCalendar("me@x", "Me", "#123456")]
    fetched = await source.fetch(calendars[0], W)
    assert [o.key for o in fetched.occurrences] == ["a", "b"]
    assert len(fetched.problems) == 1


def test_google_details():
    o = google.parse({"id": "i", "start": {"date": "2026-11-30"}, "end": {"date": "2026-12-01"}, "transparency": "transparent",
                      "attendees": [{"self": True, "responseStatus": "declined"}], "description": "<b>Hi</b><br>there"})
    assert o.all_day and o.end == date(2026, 12, 1) and not o.busy and o.response == "declined"
    assert o.description == "Hi\nthere" and o.title == "(no title)"
    assert google.parse({"id": "i", "eventType": "workingLocation", "start": {"date": "2026-11-30"}}) is None


async def test_an_expired_login_is_told_apart():
    source = GoogleSource(GOOGLE, client(lambda r: httpx.Response(400, json={"error": "invalid_grant"})))
    with pytest.raises(LoginError, match="log in again"):
        await source.calendars()


async def test_retries_then_gives_up():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, text="ok")

    async with client(handler) as c:
        assert (await base.request(c, "GET", "https://x/")).text == "ok"

    def down(request):
        raise httpx.ConnectError("no")

    with pytest.raises(ProviderError):
        async with client(down) as c:
            await base.request(c, "GET", "https://x/")


# --- outlook

def outlook_account(**kw):
    return Account("o", "outlook", "o", {"client_id": "c", "refresh_token": "seed"}, **kw)


EVENT = {"id": "AAA", "iCalUId": "u", "subject": "Sync", "isAllDay": False, "showAs": "busy",
         "start": {"dateTime": "2026-11-30T08:00:00.0000000", "timeZone": "UTC"},
         "end": {"dateTime": "2026-11-30T09:00:00.0000000", "timeZone": "UTC"}}


async def test_outlook_rotates_the_token_and_pages():
    saved = []

    def handler(request):
        if request.url.host == "login.microsoftonline.com":
            assert b"refresh_token=stored" in request.content
            return httpx.Response(200, json={"access_token": "t", "refresh_token": "next"})
        if request.url.path.endswith("/calendars"):
            return httpx.Response(200, json={"value": [{"id": "c1", "name": "Calendar", "hexColor": ""}]})
        if "page" in request.url.params:
            return httpx.Response(200, json={"value": [{**EVENT, "id": "BBB"}]})
        assert "ImmutableId" in request.headers["Prefer"]
        return httpx.Response(200, json={"value": [EVENT], "@odata.nextLink": "https://graph.microsoft.com/v1.0/x?page=2"})

    source = OutlookSource(outlook_account(), client(handler), lambda: "stored", saved.append)
    [calendar] = await source.calendars()
    assert [o.key for o in (await source.fetch(calendar, W)).occurrences] == ["AAA", "BBB"]
    assert saved == ["next"]


async def test_outlook_falls_back_to_the_configured_token():
    def handler(request):
        if b"refresh_token=stale" in request.content:
            return httpx.Response(400, json={"error": "invalid_grant"})
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(200, json={"value": []})

    assert await OutlookSource(outlook_account(), client(handler), lambda: "stale", print).calendars() == []


async def test_outlook_does_not_send_the_token_elsewhere():
    def handler(request):
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "t"})
        assert request.url.host == "graph.microsoft.com"
        return httpx.Response(200, json={"value": [], "@odata.nextLink": "https://evil.example/x"})

    with pytest.raises(ProviderError, match="another host"):
        await OutlookSource(outlook_account(), client(handler), lambda: None, print).calendars()


def test_outlook_details():
    o = outlook.parse({**EVENT, "showAs": "free", "responseStatus": {"response": "tentativelyAccepted"},
                       "onlineMeeting": {"joinUrl": "https://teams/x"}})
    assert o.start == datetime(2026, 11, 30, 8, tzinfo=timezone.utc)
    assert not o.busy and o.response == "tentative" and o.meeting_url == "https://teams/x"
    d = outlook.parse({**EVENT, "isAllDay": True, "start": {"dateTime": "2026-11-30T00:00:00.0000000", "timeZone": "UTC"},
                       "end": {"dateTime": "2026-12-01T00:00:00.0000000", "timeZone": "UTC"}})
    assert (d.start, d.end) == (date(2026, 11, 30), date(2026, 12, 1))
    assert outlook.parse({**EVENT, "isCancelled": True}) is None


async def test_naming_a_missing_calendar_fails_loudly():
    def handler(request):
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(200, json={"value": [{"id": "c1", "name": "Calendar"}]})

    with pytest.raises(ProviderError, match="Nope.*the account has Calendar"):
        await OutlookSource(outlook_account(calendars=("Calendar", "Nope")), client(handler), lambda: None, print).calendars()


# --- caldav

ICLOUD = Account("i", "icloud", "i", {"username": "me@example.com", "app_password": "p"})


def ics(*events):
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:x", *events, "END:VCALENDAR", ""])


def vevent(*lines):
    return "\r\n".join(["BEGIN:VEVENT", "DTSTAMP:20261101T000000Z", *lines, "END:VEVENT"])


def ms(*responses):
    return httpx.Response(207, text='<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" '
                          'xmlns:a="http://apple.com/ns/ical/">' + "".join(responses) + "</d:multistatus>")


def prop(href, body):
    return f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{body}</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"


async def test_icloud_discovery_and_fetch():
    def handler(request):
        url = str(request.url)
        assert request.headers["Authorization"].startswith("Basic ")
        if url == "https://caldav.icloud.com/":
            return ms(prop("/", "<d:current-user-principal><d:href>/1/principal/</d:href></d:current-user-principal>"))
        if url == "https://caldav.icloud.com/1/principal/":
            return ms(prop("/", "<c:calendar-home-set><d:href>https://p12-caldav.icloud.com:443/1/calendars/</d:href></c:calendar-home-set>"))
        if request.method == "PROPFIND":
            cal = "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
            return ms(prop("/1/calendars/", "<d:resourcetype><d:collection/></d:resourcetype>"),
                      prop("/1/calendars/home/", cal + "<d:displayname>Home</d:displayname><a:calendar-color>#FF9500FF</a:calendar-color>"),
                      prop("/1/calendars/todo/", cal + '<c:supported-calendar-component-set><c:comp name="VTODO"/></c:supported-calendar-component-set>'))
        good = ics(vevent("UID:a", "SUMMARY:A", "DTSTART:20261130T090000Z", "DTEND:20261130T100000Z"))
        return ms(prop("/a.ics", f"<c:calendar-data>{good}</c:calendar-data>"),
                  prop("/b.ics", "<c:calendar-data>BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART:rubbish\nEND:VEVENT\nEND:VCALENDAR</c:calendar-data>"))

    source = DavSource(ICLOUD, client(handler), TZ)
    [calendar] = await source.calendars()
    assert calendar == SourceCalendar("https://p12-caldav.icloud.com:443/1/calendars/home/", "Home", "#FF9500")
    fetched = await source.fetch(calendar, W)
    assert [o.key for o in fetched.occurrences] == ["a"] and len(fetched.problems) == 1


@pytest.mark.parametrize("to", ["https://evil.example/", "http://caldav.icloud.com/", "https://evilicloud.com/", "https://caldav.icloud.com.evil.example/"])
async def test_the_app_password_stays_with_icloud(to):
    def handler(request):
        assert str(request.url) == "https://caldav.icloud.com/"
        return httpx.Response(302, headers={"Location": to})

    with pytest.raises(ProviderError, match="another host"):
        await DavSource(ICLOUD, client(handler), TZ).calendars()


async def test_a_refused_app_password():
    with pytest.raises(LoginError):
        await DavSource(ICLOUD, client(lambda r: httpx.Response(401)), TZ).calendars()


SERIES = ("UID:s", "SUMMARY:Weekly", "DTSTART;TZID=Europe/Berlin:20261102T090000", "DTEND;TZID=Europe/Berlin:20261102T093000",
          "RRULE:FREQ=WEEKLY;COUNT=4", "EXDATE;TZID=Europe/Berlin:20261109T090000")


def test_series_with_exception_and_move():
    plain_series = expand(ics(vevent(*SERIES)), W, TZ)
    moved = expand(ics(vevent(*SERIES), vevent("UID:s", "SUMMARY:Moved", "RECURRENCE-ID;TZID=Europe/Berlin:20261116T090000",
                                               "DTSTART;TZID=Europe/Berlin:20261117T150000", "DTEND;TZID=Europe/Berlin:20261117T153000")), W, TZ)
    assert len(plain_series) == len(moved) == 3  # four, less the EXDATE
    # A moved occurrence keeps its key.
    assert sorted(o.key for o in plain_series) == sorted(o.key for o in moved) == [
        "s/20261102T080000Z", "s/20261116T080000Z", "s/20261123T080000Z"]
    assert next(o for o in moved if o.title == "Moved").start == datetime(2026, 11, 17, 15, tzinfo=TZ)


def test_a_single_event_keeps_its_key_when_moved():
    a = expand(ics(vevent("UID:x", "DTSTART:20261130T090000Z", "DURATION:PT1H")), W, TZ)
    b = expand(ics(vevent("UID:x", "DTSTART:20261201T090000Z", "DURATION:PT2H")), W, TZ)
    assert a[0].key == b[0].key == "x" and b[0].end - b[0].start == timedelta(hours=2)


def test_floating_all_day_and_answers():
    [o] = expand(ics(vevent("UID:f", "DTSTART:20261130T090000", "DTEND:20261130T100000",
                            "ORGANIZER;CN=Bo:mailto:bo@example.com", "ATTENDEE;PARTSTAT=DECLINED:mailto:ME@example.com")), W, TZ, {"me@example.com"})
    assert o.start == datetime(2026, 11, 30, 9, tzinfo=TZ) and o.response == "declined" and o.organizer == "Bo"
    [d] = expand(ics(vevent("UID:d", "DTSTART;VALUE=DATE:20261130", "TRANSP:TRANSPARENT")), W, TZ)
    assert d.all_day and d.end == date(2026, 12, 1) and not d.busy
    assert expand(ics(vevent("UID:c", "DTSTART:20261130T090000Z", "STATUS:CANCELLED")), W, TZ) == []


# --- shared

def test_uids_from_graph_match_the_invitation():
    head = "040000008200E00074C5B7101A82E008"
    tail = "A0B1C2D3E4F50000" + "00" * 8 + "10000000" + "AB" * 16
    assert normalize_uid(head + "07EA0B1E" + tail) == normalize_uid((head + "00000000" + tail).lower())
    wrapped = head + "00000000" + "00" * 16 + "20000000" + (b"vCal-Uid\x01\x00\x00\x00abc@google.com\x00").hex()
    assert normalize_uid(wrapped) == "abc@google.com"
    assert normalize_uid("abc@google.com") == "abc@google.com"


def test_text():
    assert plain("write to <bo@example.com>") == "write to <bo@example.com>"
    assert plain("<div>a</div><style>x</style><p>b &amp; c</p>") == "a\nb & c"
    assert find_meeting_url("", "see https://us02web.zoom.us/j/123?pwd=x>") == "https://us02web.zoom.us/j/123?pwd=x"
    assert find_meeting_url("https://example.com/zoom.us/j/1") == ""
