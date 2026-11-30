import time
from datetime import date, timedelta

from calendling.model import SourceCalendar, occurrence_id
from conftest import TZ, WINDOW, at, occ


def ids(world):
    return {r["key"] for r in world.store.events(0, 1e11)}


def test_create_update_unchanged(world):
    assert world.put(world.work, occ("a"))["created"] == 1
    assert world.put(world.work, occ("a"))["unchanged"] == 1
    assert world.put(world.work, occ("a", title="new"))["updated"] == 1
    assert [r["title"] for r in world.store.events(0, 1e11)] == ["new"]


def test_deleted_and_back(world):
    world.put(world.work, occ("a"), occ("b"))
    assert world.put(world.work, occ("a"))["deleted"] == 1
    assert ids(world) == {"a"}
    assert world.put(world.work, occ("a"), occ("b"))["updated"] == 1
    assert ids(world) == {"a", "b"}


def test_history_outside_the_window_is_kept(world):
    world.put(world.work, occ("old", at(-200)), occ("far", at(700)), occ("edge", WINDOW.start), occ("a"))
    world.put(world.work, occ("a"))
    assert ids(world) == {"old", "far", "edge", "a"}


def test_an_incomplete_fetch_deletes_nothing_and_says_so(world):
    world.put(world.work, occ("a"), occ("b"))
    assert world.put(world.work, occ("a"), problems=["b: bad"])["deleted"] == 0
    assert ids(world) == {"a", "b"}
    assert "could not be read" in world.store.calendars()[1]["warning"]


def test_a_mass_deletion_needs_a_second_opinion(world):
    many = [occ(str(i)) for i in range(20)]
    world.put(world.work, *many)
    assert world.put(world.work)["held"] == 20
    assert len(ids(world)) == 20
    world.put(world.work, *many)  # a glitch: the hold is off again
    assert world.put(world.work)["held"] == 20
    assert world.put(world.work)["deleted"] == 20
    assert not ids(world)


def test_a_move_remembers_where_it_was(world):
    world.put(world.work, occ("a", at(1)))
    world.put(world.work, occ("a", at(300)))
    start, end = at(0).timestamp(), at(2).timestamp()
    assert [r["key"] for r in world.store.history(world.work, start, end)] == ["a"]
    assert not world.store.events(start, end)


def test_all_day_is_midnight_to_midnight_at_home(world):
    world.put(world.work, occ("d", date(2027, 1, 5), date(2027, 1, 7)))
    row = world.store.event(occurrence_id(world.work, "d"))
    assert (row["end_at"] - row["start_at"]) == 2 * 86400 and row["start_date"] == "2027-01-05"


def test_removed_calendars_are_hidden_and_come_back(world):
    world.put(world.work, occ("a"))
    world.store.set_calendars("work", [SourceCalendar("other", "Other")], time.time())
    assert not ids(world)
    world.store.set_calendars("work", [SourceCalendar("w1", "Meetings")], time.time())
    assert ids(world) == {"a"}


def test_accounts_no_longer_configured_are_forgotten(world):
    world.store.save_token("work", "s", "t")
    world.put(world.work, occ("a"))
    world.store.set_accounts([("home", "icloud", "home")], time.time())
    assert world.store.token("work") is None and not ids(world)


def test_prune_drops_only_old_deletions(world):
    world.put(world.work, occ("a", at(-5)), occ("b", at(-5)), occ("c", at(5)))
    world.put(world.work, occ("b", at(-5)))
    world.store.prune(at(0).timestamp())
    assert {r["key"] for r in world.store.history(world.work)} == {"b", "c"}


def test_schema_survives_a_restart(tmp_path):
    from calendling.store import open_store

    for _ in range(2):
        s = open_store(f"sqlite:///{tmp_path}/x.db")
        s.set_accounts([("a", "icloud", "A")], 1.0)
        assert s.accounts()[0]["name"] == "A"
        s.close()
