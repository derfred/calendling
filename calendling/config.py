"""Settings from the environment (and .env in development)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from functools import cached_property, lru_cache
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

ACCOUNT_ID = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?")

# Keys an account must have, per provider.
REQUIRED = {
    "google": ("client_id", "client_secret", "refresh_token"),
    "outlook": ("client_id", "refresh_token"),
    "icloud": ("username", "app_password"),
    "caldav": ("url", "username", "app_password"),
}


class ConfigError(ValueError):
    """The settings cannot be used. Its message never contains a secret."""


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


@dataclass(frozen=True)
class Account:
    id: str
    provider: str
    name: str
    secrets: dict = field(repr=False)
    calendars: tuple[str, ...] = ()  # names or provider IDs; empty: the provider's default set
    emails: tuple[str, ...] = ()  # the user's own addresses, to find their answer to an invitation


def parse_accounts(text: str) -> list[Account]:
    """ACCOUNTS: a JSON array of accounts. See README."""
    if not text:
        return []
    try:
        raw = json.loads(text)
    except ValueError:  # not chained: the parser's error quotes nothing, but keep the text away from logs
        raise ConfigError("ACCOUNTS is not valid JSON") from None
    if not isinstance(raw, list):
        raise ConfigError("ACCOUNTS must be a JSON array")
    out: list[Account] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(f"ACCOUNTS[{i}] must be an object")
        item = dict(item)
        account_id, provider = item.pop("id", ""), item.pop("provider", "")
        if not isinstance(account_id, str) or not ACCOUNT_ID.fullmatch(account_id):
            raise ConfigError(f"ACCOUNTS[{i}].id must be lowercase letters, digits and dashes")
        if provider not in REQUIRED:
            raise ConfigError(f"account {account_id}: provider must be one of {', '.join(REQUIRED)}")
        if missing := [k for k in REQUIRED[provider] if not isinstance(item.get(k), str) or not item[k]]:
            raise ConfigError(f"account {account_id}: missing {', '.join(missing)}")
        if any(a.id == account_id for a in out):
            raise ConfigError(f"account {account_id} is listed twice")
        lists = {}
        for key in ("calendars", "emails"):
            value = item.pop(key, [])
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ConfigError(f"account {account_id}: {key} must be a list of strings")
            lists[key] = tuple(value)
        out.append(Account(account_id, provider, str(item.pop("name", "") or account_id), item, **lists))
    return out


@dataclass(frozen=True)
class Settings:
    # The accounts to read, with their credentials (JSON). Missing or invalid: the server starts,
    # serves what the database holds, and /api/status says what is wrong.
    accounts_json: str = field(default_factory=lambda: _env("ACCOUNTS"), repr=False)
    # Encrypts the refresh tokens Microsoft rotates. Any long random string.
    token_key: str = field(default_factory=lambda: _env("TOKEN_KEY"), repr=False)
    # postgresql://..., or sqlite:///relative.db, sqlite:////abs/path.db, sqlite://:memory:.
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL", "sqlite:///calendling.sqlite3"), repr=False)
    # The user's zone: days start here, bare dates mean it, floating and all-day events are in it.
    timezone: str = field(default_factory=lambda: _env("TIMEZONE", "Europe/Berlin"))
    sync_interval_s: int = field(default_factory=lambda: int(_env("SYNC_INTERVAL_S", "600")))
    # What each sync reads. AFFiNE asks for -90 to +180 days, so keep the window at least that wide.
    past_days: int = field(default_factory=lambda: int(_env("PAST_DAYS", "92")))
    future_days: int = field(default_factory=lambda: int(_env("FUTURE_DAYS", "365")))
    # A calendar not read successfully for this long is reported as stale.
    stale_after_s: int = field(default_factory=lambda: int(_env("STALE_AFTER_S", "3600")))
    http_timeout_s: float = field(default_factory=lambda: float(_env("HTTP_TIMEOUT_S", "30")))
    # Hosts the MCP endpoint answers to (DNS rebinding protection). Empty turns the check off.
    mcp_allowed_hosts: list[str] = field(
        default_factory=lambda: [h for h in _env("MCP_ALLOWED_HOSTS").split(",") if h]
    )

    @cached_property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def accounts(self) -> list[Account]:
        accounts = parse_accounts(self.accounts_json)
        if not self.token_key and any(a.provider == "outlook" for a in accounts):
            raise ConfigError("TOKEN_KEY must be set: Microsoft rotates refresh tokens, and they are stored encrypted")
        return accounts


@lru_cache
def get_settings() -> Settings:
    return Settings()
