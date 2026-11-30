import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from calendling.config import Settings
from calendling.model import Fetched, Occurrence, SourceCalendar, Window, calendar_id
from calendling.service import Service, set_service
from calendling.store import PostgresStore, SQLiteStore

TZ = ZoneInfo("Europe/Berlin")
SCHEMA = "calendling_test"


def empty_postgres(url: str) -> str:
    """The URL of an empty database on the server at TEST_DATABASE_URL: tests use only the schema
    SCHEMA in it, and drop that."""
    import psycopg

    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.execute(f"CREATE SCHEMA {SCHEMA}")
    return url + ("&" if "?" in url else "?") + "options=" + quote(f"-csearch_path={SCHEMA}")


@pytest.fixture(params=["sqlite", "postgres"])
def store(request):
    if request.param == "sqlite":
        s = SQLiteStore(":memory:")
    else:
        if not (url := os.environ.get("TEST_DATABASE_URL")):
            pytest.skip("TEST_DATABASE_URL is not set")
        s = PostgresStore(empty_postgres(url))
    yield s
    s.close()


def at(days: float = 0, hour: int = 10, minute: int = 0) -> datetime:
    """A time in the user's zone, days from today."""
    day = datetime.now(TZ).date() + timedelta(days=days)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)


def occ(key: str, start=None, end=None, **kwargs) -> Occurrence:
    start = at(1) if start is None else start
    end = start + (timedelta(hours=1) if isinstance(start, datetime) else timedelta(days=1)) if end is None else end
    return Occurrence(key=key, uid=kwargs.pop("uid", f"uid-{key}"), title=kwargs.pop("title", key), start=start, end=end, **kwargs)


WINDOW = Window.around(datetime.now(TZ), 92, 365)


class World:
    """Two accounts with a calendar each, filled by hand."""

    work = calendar_id("work", "w1")
    home = calendar_id("home", "h1")

    def __init__(self, store):
        settings = Settings(
            accounts_json='[{"id":"work","provider":"outlook","name":"Work","client_id":"c","refresh_token":"seed"},'
                          '{"id":"home","provider":"icloud","username":"me@example.com","app_password":"p"}]',
            token_key="k", database_url="", timezone="Europe/Berlin", mcp_allowed_hosts=[])
        self.settings, self.store = settings, store
        self.service = Service.build(settings, store)
        store.set_calendars("work", [SourceCalendar("w1", "Meetings", "#112233")], time.time())
        store.set_calendars("home", [SourceCalendar("h1", "Family")], time.time())
        for a in ("work", "home"):
            store.account_result(a, time.time(), None)

    def put(self, cid, *occurrences, problems=(), now=None):
        return self.store.apply(cid, Fetched(list(occurrences), list(problems)), WINDOW, TZ, now or time.time())


@pytest.fixture
def world(store):
    w = World(store)
    set_service(w.service)
    yield w
    set_service(None)


@pytest.fixture
def client(world):
    from fastapi.testclient import TestClient

    from calendling.app import create_app

    return TestClient(create_app())  # not entered: no sync
