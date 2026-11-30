import xml.etree.ElementTree as ET
from datetime import timedelta

import icalendar
import pytest

from calendling.model import occurrence_id
from conftest import at, occ

D, C = "{DAV:}", "{urn:ietf:params:xml:ns:caldav}"


def dav(client, method, path, body="", depth="0"):
    return client.request(method, path, content=body, headers={"Depth": depth}, follow_redirects=False)


def query(client, cid, start=None, end=None):
    rng = f'<C:time-range start="{start}" end="{end}"/>' if start else ""
    r = dav(client, "REPORT", f"/dav/calendars/{cid}/", f"""<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
      <D:prop><D:getetag/><C:calendar-data/></D:prop><C:filter><C:comp-filter name="VCALENDAR"><C:comp-filter name="VEVENT">{rng}
      </C:comp-filter></C:comp-filter></C:filter></C:calendar-query>""", "1")
    assert r.status_code == 207, r.text
    return {x.findtext(f"{D}href"): icalendar.Calendar.from_ical(x.findtext(f".//{C}calendar-data")).walk("VEVENT")[0]
            for x in ET.fromstring(r.content)}


def test_discovery(world, client):
    assert client.get("/.well-known/caldav").status_code == 404  # AFFiNE then uses its serverUrl
    assert dav(client, "PROPFIND", "/.well-known/caldav").headers["Location"] == "/dav/"
    ask = '<D:propfind xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav"><D:prop><D:current-user-principal/><C:calendar-home-set/><D:nope/></D:prop></D:propfind>'
    r = ET.fromstring(dav(client, "PROPFIND", "/dav/", ask).content)
    assert r.findtext(f".//{D}current-user-principal/{D}href") == "/dav/principal/"
    assert r.findtext(f".//{C}calendar-home-set/{D}href") == "/dav/calendars/"
    assert [p.findtext(f"{D}status") for p in r.iter(f"{D}propstat")] == ["HTTP/1.1 200 OK", "HTTP/1.1 404 Not Found"]


def test_calendar_list(world, client):
    r = ET.fromstring(dav(client, "PROPFIND", "/dav/calendars/", depth="1").content)
    names = [x.findtext(f".//{D}displayname") for x in r if x.find(f".//{D}resourcetype/{C}calendar") is not None]
    assert names == ["Family (home)", "Meetings (Work)"]
    assert "TZID:Europe/Berlin" in r.findtext(f".//{C}calendar-timezone")


def test_occurrences_are_utc_with_an_end(world, client):
    world.put(world.work, occ("a", title="A & <B>; ]]> c,d\x0b", location="L", url="https://o/x", meeting_url="https://m/y", description="text"))
    [(href, e)] = query(client, world.work).items()
    assert href == f"/dav/calendars/{world.work}/{occurrence_id(world.work, 'a')}.ics"
    assert e["SUMMARY"].replace("\x0b", "") == "A & <B>; ]]> c,d" and e["DESCRIPTION"] == "text\nhttps://m/y\nhttps://o/x"
    assert e.decoded("DTSTART") == at(1) and e.decoded("DTEND") == at(1) + timedelta(hours=1)
    assert e["DTSTART"].to_ical().endswith(b"Z") and "RRULE" not in e


def test_deleted_and_declined_are_sent_as_cancelled(world, client):
    world.put(world.work, occ("a"), occ("b"))
    before = query(client, world.work)
    world.put(world.work, occ("b", response="declined"))
    after = query(client, world.work)
    assert before.keys() == after.keys()
    assert {str(e["STATUS"]) for e in after.values()} == {"CANCELLED"}
    href = next(iter(after))
    assert client.get(href).status_code == 404


def test_moved_out_of_the_range_is_still_reported(world, client):
    world.put(world.work, occ("a", at(1)))
    world.put(world.work, occ("a", at(300)))
    stamp = lambda d: f"{at(d):%Y%m%dT000000Z}"
    [e] = query(client, world.work, stamp(0), stamp(180)).values()
    assert e.decoded("DTSTART") == at(300)
    assert not query(client, world.work, stamp(-20), stamp(-10))


def test_listing_and_multiget_have_only_live_events(world, client):
    world.put(world.work, occ("a"), occ("b"))
    world.put(world.work, occ("a"))
    path = f"/dav/calendars/{world.work}/"
    hrefs = [x.findtext(f"{D}href") for x in ET.fromstring(dav(client, "PROPFIND", path, depth="1").content)]
    live, gone = (f"{path}{occurrence_id(world.work, k)}.ics" for k in "ab")
    assert hrefs == [path, live]
    r = dav(client, "REPORT", path, f'<C:calendar-multiget xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav"><D:prop><C:calendar-data/></D:prop>'
            f'<D:href>{live}</D:href><D:href>{gone}</D:href></C:calendar-multiget>')
    assert [x.find(f".//{C}calendar-data") is not None for x in ET.fromstring(r.content)] == [True, False]
    assert client.get(live).headers["content-type"].startswith("text/calendar")


@pytest.mark.parametrize("method", ["PUT", "DELETE", "MKCALENDAR", "PROPPATCH", "MOVE", "POST"])
def test_writes_are_refused(world, client, method):
    world.put(world.work, occ("a"))
    for path in (f"/dav/calendars/{world.work}/", f"/dav/calendars/{world.work}/{occurrence_id(world.work, 'a')}.ics", "/dav/"):
        assert dav(client, method, path, "x").status_code == 403


def test_what_it_refuses(world, client):
    path = f"/dav/calendars/{world.work}/"
    assert dav(client, "REPORT", path, '<D:sync-collection xmlns:D="DAV:"/>').status_code == 403
    assert dav(client, "REPORT", path, "<x").status_code == 400
    assert dav(client, "REPORT", path, '<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>').status_code == 400
    assert dav(client, "PROPFIND", "/dav/calendars/nope/").status_code == 404
    assert dav(client, "REPORT", path, "x" * 1100000).status_code == 413
    assert "calendar-access" in dav(client, "OPTIONS", path).headers["DAV"]
