import time
from datetime import timedelta

import pytest

from conftest import at, occ


def get(client, path, **params):
    r = client.get(path, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_merging_copies(world, client):
    world.put(world.work, occ("a", uid="m", title="Review", response="accepted"))
    world.put(world.home, occ("b", uid="m", title="Review (invite)", response="needsAction"), occ("c", title="Dinner", start=at(1, 19)))
    events = get(client, "/api/events")["events"]
    assert [(e["title"], e.get("also_in")) for e in events] == [("Review", ["Family"]), ("Dinner", None)]
    assert len(get(client, "/api/events", merge="false")["events"]) == 3
    one = get(client, f"/api/events/{events[0]['id']}")
    assert one["also_in"] == ["Family"]


def test_two_events_of_one_calendar_are_never_merged(world, client):
    world.put(world.work, occ("a", uid="m"), occ("b", uid="m"))
    assert len(get(client, "/api/events")["events"]) == 2


def test_declined(world, client):
    world.put(world.work, occ("a", uid="m", response="declined"))
    world.put(world.home, occ("b", uid="m"))
    assert get(client, "/api/events")["events"] == []
    assert len(get(client, "/api/events", include_declined="true")["events"]) == 1
    assert get(client, "/api/free-busy")["busy"] == []


def test_ranges_search_and_filters(world, client):
    world.put(world.work, occ("a", at(3), title="Budget", location="Room 5"), occ("late", at(30)))
    world.put(world.home, occ("b", at(3)))
    day = at(3).date().isoformat()
    assert {e["title"] for e in get(client, "/api/events", **{"from": day, "to": day})["events"]} == {"Budget", "b"}
    assert {e["title"] for e in get(client, "/api/events", calendar="work")["events"]} == {"Budget"}
    assert {e["title"] for e in get(client, "/api/events", q="room budget")["events"]} == {"Budget"}
    assert client.get("/api/events", params={"from": "soon"}).status_code == 400
    assert client.get("/api/events", params={"from": day, "to": "2020-01-01"}).status_code == 400
    assert client.get("/api/events", params={"calendar": "nope"}).status_code == 404
    assert client.get("/api/events/nope").status_code == 404


def test_all_day(world, client):
    day = at(2).date()
    world.put(world.work, occ("d", day, day + timedelta(days=2)))
    [e] = get(client, "/api/events")["events"]
    assert (e["start"], e["end"], e["all_day"]) == (day.isoformat(), (day + timedelta(days=2)).isoformat(), True)


def test_free_busy(world, client):
    day = at(1).date().isoformat()
    world.put(world.work, occ("a", at(1, 10), at(1, 11)), occ("b", at(1, 10, 30), at(1, 12)), occ("free", at(1, 14), busy=False))
    world.put(world.home, occ("c", at(1, 12, 10), at(1, 13)))
    body = get(client, "/api/free-busy", **{"from": day, "to": day})
    times = lambda items: [(i["start"][11:16], i["end"][11:16]) for i in items]
    assert times(body["busy"]) == [("10:00", "12:00"), ("12:10", "13:00")]
    assert times(body["free"]) == [("09:00", "10:00"), ("13:00", "18:00")]
    assert client.get("/api/free-busy", params={"day_start": "x"}).status_code == 400


def test_staleness_is_in_every_answer(world, client):
    world.put(world.work, occ("a"), now=time.time() - 7200)
    world.put(world.home)
    for path in ("/api/events", "/api/free-busy"):
        assert get(client, path)["stale"] == ["Meetings (Work)"]
    r = client.get("/api/status")
    assert r.status_code == 503
    world.put(world.work, occ("a"))
    assert "stale" not in get(client, "/api/events")
    assert get(client, "/api/status")["ok"]


def test_an_account_never_read_is_stale(world, client):
    world.store.set_accounts([("work", "outlook", "Work"), ("home", "icloud", "home"), ("new", "google", "New")], time.time())
    world.put(world.work), world.put(world.home)
    assert get(client, "/api/events")["stale"] == ["New"]


def test_probes_and_page(client):
    assert get(client, "/healthz") == get(client, "/readyz") == {"ok": True}
    page = client.get("/")
    assert "Calendling" in page.text and "default-src 'none'" in page.headers["Content-Security-Policy"]
    assert client.post("/api/sync").status_code == 202


async def test_mcp_tools(world):
    from mcp.server.mcpserver.exceptions import ToolError

    from calendling.mcp_server import mcp

    world.put(world.work, occ("a", description="x" * 1000))
    tools = {t.name for t in await mcp.list_tools()}
    assert tools == {"list_calendars", "list_events", "search_events", "get_event", "free_busy", "source_status"}
    found = str(await mcp.call_tool("list_events", {}))
    assert "…" in found and "Meetings" in found
    with pytest.raises(ToolError, match="no calendar"):
        await mcp.call_tool("list_events", {"calendar": "nope"})
    with pytest.raises(ToolError, match="empty"):
        await mcp.call_tool("search_events", {"query": " "})
