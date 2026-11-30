import time

import pytest

from calendling.config import ConfigError, Settings, parse_accounts
from calendling.model import Fetched, SourceCalendar
from calendling.sources import LoginError, ProviderError
from calendling.sync import Syncer
from calendling.tokens import TokenBox
from conftest import World, occ


class Fake:
    def __init__(self, calendars, fetch):
        self._calendars, self._fetch = calendars, fetch

    async def calendars(self):
        if isinstance(self._calendars, Exception):
            raise self._calendars
        return self._calendars

    async def fetch(self, calendar, window):
        result = self._fetch[calendar.external_id]
        if isinstance(result, Exception):
            raise result
        return Fetched(result)


def syncer(world, work, home=None):
    sources = {"work": work, "home": home or Fake([SourceCalendar("h1", "Family")], {"h1": [occ("h")]})}
    return Syncer(world.settings, world.store, lambda account, *a: sources[account.id])


def titles(world):
    return {r["title"] for r in world.store.events(0, 1e11)}


async def test_one_failure_leaves_the_rest(world):
    world.put(world.work, occ("kept"))
    two = [SourceCalendar("w1", "Meetings"), SourceCalendar("w2", "Second")]
    await syncer(world, Fake(two, {"w1": ProviderError("HTTP 500"), "w2": [occ("second")]})).sync()
    assert titles(world) == {"kept", "second", "h"}
    calendars = {c["name"]: c for c in world.store.calendars()}
    assert calendars["Meetings"]["error"] == "HTTP 500" and calendars["Second"]["error"] is None
    assert {a["id"]: a["error"] for a in world.store.accounts()} == {"work": "1 calendar(s) failed", "home": None}


@pytest.mark.parametrize("failure", [LoginError("expired"), RuntimeError("boom"), []])
async def test_a_failed_login_keeps_everything(world, failure):
    world.put(world.work, occ("kept"))
    await syncer(world, Fake(failure, {})).sync()
    assert titles(world) == {"kept", "h"}
    assert world.store.accounts()[1]["error"]


async def test_unexpected_errors_do_not_reach_the_status_verbatim(world):
    await syncer(world, Fake(RuntimeError("secret detail"), {})).sync()
    assert "secret" not in world.store.accounts()[1]["error"]


async def test_rotated_tokens_are_stored_until_the_login_changes(world):
    s = syncer(world, None)
    account = s.accounts[0]
    s._save(account, "rotated")
    assert "rotated" not in str(world.store.token("work"))
    assert s._load(account) == "rotated"
    account.secrets["refresh_token"] = "new login"
    assert s._load(account) is None


def test_tokens_under_another_key_are_ignored():
    assert TokenBox("a").open(TokenBox("b").seal("x")) is None


def test_broken_configuration_keeps_serving(world):
    world.put(world.work, occ("a"))
    for accounts in ("", "{", "[{}]"):
        s = Syncer(Settings(accounts_json=accounts, token_key="k"), world.store)
        assert s.config_error and not s.request()
    assert titles(world) == {"a"}


@pytest.mark.parametrize("text, message", [
    ('{"a":1}', "array"), ('[{"id":"A b","provider":"icloud"}]', "lowercase"),
    ('[{"id":"a","provider":"yahoo"}]', "one of"), ('[{"id":"a","provider":"icloud","username":"u"}]', "app_password"),
    ('[{"id":"a","provider":"icloud","username":"u","app_password":"p","calendars":"x"}]', "list"),
])
def test_account_errors(text, message):
    with pytest.raises(ConfigError, match=message):
        parse_accounts(text)


def test_secrets_stay_out_of_reprs():
    [a] = parse_accounts('[{"id":"a","provider":"icloud","username":"u","app_password":"hunter2"}]')
    assert "hunter2" not in repr(a)
    with pytest.raises(ConfigError, match="TOKEN_KEY"):
        Settings(accounts_json='[{"id":"a","provider":"outlook","client_id":"c","refresh_token":"r"}]', token_key="").accounts()


async def test_request_is_throttled(world):
    s = syncer(world, Fake([SourceCalendar("w1", "M")], {"w1": []}))
    assert s.request()
    await s.sync()
    assert not s.request()
    s._last = time.time() - 60
    assert s.request()
