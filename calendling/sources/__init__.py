"""The providers calendars are read from. Nothing here can write to one."""

from __future__ import annotations

from typing import Callable

import httpx

from ..config import Account, Settings
from .base import LoginError, ProviderError, Source
from .dav import DavSource
from .google import GoogleSource
from .outlook import OutlookSource

__all__ = ["LoginError", "ProviderError", "Source", "open_source"]


def open_source(account: Account, settings: Settings, client: httpx.AsyncClient,
                load_token: Callable[[], str | None], save_token: Callable[[str], None]) -> Source:
    """load_token and save_token keep the refresh token a provider rotated, across restarts."""
    if account.provider == "google":
        return GoogleSource(account, client, load_token, save_token)
    if account.provider == "outlook":
        return OutlookSource(account, client, load_token, save_token)
    return DavSource(account, client, settings.tz)
