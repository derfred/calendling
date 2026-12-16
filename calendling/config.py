"""Settings from the environment (and .env in development)."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cached_property, lru_cache
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

ACCOUNT_ID = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?")
# ACCOUNTS1, ACCOUNTS2, ...: one account object each, instead of an element of ACCOUNTS.
ACCOUNTS_SINGLE = re.compile(r"ACCOUNTS(\d+)\Z")

# Keys an account must have, per provider. OAuth providers take refresh_token optionally:
# without it, the login is managed through the web page (see login.py and app.py).
REQUIRED = {
    "google": ("client_id", "client_secret"),
    "outlook": ("client_id",),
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


def seed(account: Account) -> str:
    """Identifies the configured refresh token in the tokens table: when it changes, the
    stored one (rotated, or from a web login) is discarded. No configured token: empty."""
    token = account.secrets.get("refresh_token")
    return hashlib.sha256(token.encode()).hexdigest() if token else ""


def _account(item: object, where: str) -> Account:
    if not isinstance(item, dict):
        raise ConfigError(f"{where} must be an object")
    item = dict(item)
    account_id, provider = item.pop("id", ""), item.pop("provider", "")
    if not isinstance(account_id, str) or not ACCOUNT_ID.fullmatch(account_id):
        raise ConfigError(f"{where}.id must be lowercase letters, digits and dashes")
    if provider not in REQUIRED:
        raise ConfigError(f"account {account_id}: provider must be one of {', '.join(REQUIRED)}")
    if missing := [k for k in REQUIRED[provider] if not isinstance(item.get(k), str) or not item[k]]:
        raise ConfigError(f"account {account_id}: missing {', '.join(missing)}")
    token = item.get("refresh_token")
    if token is not None and (not isinstance(token, str) or not token):
        raise ConfigError(f"account {account_id}: refresh_token must be a non-empty string, or absent")
    lists = {}
    for key in ("calendars", "emails"):
        value = item.pop(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"account {account_id}: {key} must be a list of strings")
        lists[key] = tuple(value)
    return Account(account_id, provider, str(item.pop("name", "") or account_id), item, **lists)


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
    out, seen = [], set()
    for i, item in enumerate(raw):
        account = _account(item, f"ACCOUNTS[{i}]")
        if account.id in seen:
            raise ConfigError(f"account {account.id} is listed twice")
        seen.add(account.id)
        out.append(account)
    return out


def parse_accounts_env(environ: Mapping[str, str]) -> list[Account]:
    """ACCOUNTS plus every ACCOUNTS<digits> variable, each holding one account object. A
    single-object variable overrides an ACCOUNTS entry with the same id; among themselves,
    the higher number wins."""
    accounts = {a.id: a for a in parse_accounts(environ.get("ACCOUNTS", ""))}
    singles = sorted((name for name in environ if ACCOUNTS_SINGLE.fullmatch(name)),
                     key=lambda name: int(name[len("ACCOUNTS"):]))
    for name in singles:
        text = environ.get(name, "").strip()
        if not text:
            continue
        try:
            raw = json.loads(text)
        except ValueError:
            raise ConfigError(f"{name} is not valid JSON") from None
        if isinstance(raw, list):
            raise ConfigError(f"{name} must be a single JSON object; an array goes in ACCOUNTS")
        account = _account(raw, name)
        accounts[account.id] = account
    return list(accounts.values())


@dataclass(frozen=True)
class Settings:
    # The accounts to read, with their credentials (JSON). Missing or invalid: the server starts,
    # serves what the database holds, and /api/status says what is wrong.
    accounts_json: str = field(default_factory=lambda: _env("ACCOUNTS"), repr=False)
    # ACCOUNTS1, ACCOUNTS2, ... from the environment: one account object each, overriding
    # ACCOUNTS entries with the same id. Tests set the field instead of the env.
    accounts_singles: dict[str, str] = field(
        default_factory=lambda: {name: _env(name) for name in os.environ if ACCOUNTS_SINGLE.fullmatch(name)},
        repr=False)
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

    @cached_property
    def public_url(self) -> str:
        """Where the page is served from; the web login redirects back to it. Default: the
        first MCP_ALLOWED_HOSTS entry, which the deployment sets to the public hostname."""
        if url := _env("PUBLIC_URL"):
            return url.rstrip("/")
        return f"https://{self.mcp_allowed_hosts[0]}" if self.mcp_allowed_hosts else ""

    def accounts(self) -> list[Account]:
        accounts = parse_accounts_env({"ACCOUNTS": self.accounts_json, **self.accounts_singles})
        # Outlook rotates refresh tokens and a web login stores its state and token: both are
        # encrypted with TOKEN_KEY. Google only needs it for a web login (no configured token).
        needs_key = any(a.provider == "outlook" or not a.secrets.get("refresh_token")
                        for a in accounts if a.provider in ("google", "outlook"))
        if not self.token_key and needs_key:
            raise ConfigError("TOKEN_KEY must be set: refresh tokens are stored encrypted")
        return accounts


@lru_cache
def get_settings() -> Settings:
    return Settings()
