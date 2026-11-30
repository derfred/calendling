"""The one set of objects every entry point uses."""

from __future__ import annotations

from dataclasses import dataclass

from .caldav import CalDAV
from .config import Settings, get_settings
from .query import Calendar
from .store import Store, open_store
from .sync import Syncer


@dataclass
class Service:
    settings: Settings
    store: Store
    syncer: Syncer
    calendar: Calendar
    caldav: CalDAV

    @classmethod
    def build(cls, settings: Settings, store: Store, **syncer_args) -> Service:
        syncer = Syncer(settings, store, **syncer_args)
        return cls(settings, store, syncer, Calendar(settings, store, syncer), CalDAV(settings, store))


_service: Service | None = None


def get_service() -> Service:
    global _service
    if _service is None:
        settings = get_settings()
        _service = Service.build(settings, open_store(settings.database_url))
    return _service


def set_service(service: Service | None) -> None:
    """For tests."""
    global _service
    _service = service
