"""What a provider offers, and the HTTP they share."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import datetime, timezone
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

import httpx

from ..config import Account
from ..model import Fetched, SourceCalendar, Window

log = logging.getLogger(__name__)

ATTEMPTS = 4
BACKOFF_S = 1.0
MAX_WAIT_S = 60.0


class ProviderError(Exception):
    """A provider did not answer usefully. The message is shown to the user and holds no secrets."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class LoginError(ProviderError):
    """The credentials no longer work: someone has to log in again."""


class Source(ABC):
    @abstractmethod
    async def calendars(self) -> list[SourceCalendar]:
        """The calendars to read."""

    @abstractmethod
    async def fetch(self, calendar: SourceCalendar, window: Window) -> Fetched:
        """Every occurrence in the window. Raises if it could not get all of them."""


async def request(client: httpx.AsyncClient, method: str, url: str, **kwargs) -> httpx.Response:
    """One request, retried with backoff on 429, 5xx and connection failures. Every request made
    here is a read (or a token refresh), so repeating one is safe."""
    host = httpx.URL(url).host
    for attempt in range(1, ATTEMPTS + 1):
        wait = min(BACKOFF_S * 2 ** (attempt - 1), MAX_WAIT_S)
        try:
            response = await client.request(method, url, **kwargs)
        except httpx.TransportError as e:
            if attempt == ATTEMPTS:
                raise ProviderError(f"{host}: {type(e).__name__}: {e}") from e
            reason = type(e).__name__
        else:
            if response.status_code != 429 and response.status_code < 500:
                return response
            if attempt == ATTEMPTS:
                return response
            reason = response.status_code
            if (after := response.headers.get("Retry-After", "")).isdigit():
                wait = min(float(after), MAX_WAIT_S)
        log.info("retrying", extra={"host": host, "reason": reason, "attempt": attempt, "wait_s": wait})
        await asyncio.sleep(wait)
    raise AssertionError("unreachable")


async def get_json(client: httpx.AsyncClient, url: str, what: str, **kwargs) -> dict:
    response = await request(client, "GET", url, **kwargs)
    if response.status_code == 401:
        raise LoginError(f"{what}: the provider refused the login", 401)
    if response.status_code != 200:
        raise ProviderError(f"{what}: HTTP {response.status_code}: {_message(response)}", response.status_code)
    return response.json()


async def refresh(client: httpx.AsyncClient, url: str, form: dict[str, str]) -> dict:
    """Trade a refresh token for an access token."""
    response = await request(client, "POST", url, data=form)
    if response.status_code == 200:
        return response.json()
    try:
        body = response.json()
    except ValueError:
        body = {}
    code = body.get("error", "") if isinstance(body, dict) else ""
    if code in ("invalid_grant", "interaction_required", "invalid_client", "unauthorized_client", "consent_required"):
        raise LoginError(f"the login has expired or was revoked ({code}): log in again", response.status_code)
    raise ProviderError(f"refreshing the login: HTTP {response.status_code} {code}".rstrip(), response.status_code)


async def oauth_access_token(client: httpx.AsyncClient, account: Account, token_url: str, form: dict[str, str],
                             load_token: Callable[[], str | None], save_token: Callable[[str], None]) -> str:
    """The access token for an OAuth account. The stored refresh token (rotated by the provider,
    or from a web login) is tried first; the configured one is the seed and the fallback when the
    stored one fails, e.g. after a database restore. A token the provider rotates is saved back."""
    stored, configured = load_token(), account.secrets.get("refresh_token")
    try:
        body = await refresh(client, token_url, {**form, "refresh_token": stored or configured or ""})
    except LoginError:
        if not configured or not stored or stored == configured:
            raise
        body = await refresh(client, token_url, {**form, "refresh_token": configured})
    if (new := body.get("refresh_token")) and new != (stored or configured):
        save_token(new)
    return body["access_token"]


def _message(response: httpx.Response) -> str:
    try:
        error = response.json().get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("code") or "")[:300]
    except (ValueError, AttributeError):
        pass
    return response.text[:200]


def pick(wanted: tuple[str, ...], found: list[SourceCalendar]) -> list[SourceCalendar]:
    """The calendars an account's `calendars` names, by name or provider ID."""
    picked: list[SourceCalendar] = []
    missing = []
    for name in wanted:
        match = [c for c in found if name in (c.external_id, c.name)]
        if not match:
            missing.append(name)
        picked += [c for c in match if c not in picked]
    if missing:
        # Not just the ones that exist: the others would count as removed.
        raise ProviderError(f"calendars not found: {', '.join(missing)}; the account has "
                            f"{', '.join(c.name for c in found) or 'none'}")
    return picked


# Tags that make a text HTML. Not any <...>: invitations are full of <name@example.com>.
_HTML = re.compile(r"</?(?:a|b|body|br|div|em|font|h[1-6]|html|i|li|ol|p|pre|span|strong|table|td|tr|u|ul)(?:\s[^>]*)?/?>",
                   re.IGNORECASE)


class _Text(HTMLParser):
    BREAKS = {"br", "p", "div", "li", "tr"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self._skip += 1
        elif tag in self.BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("style", "script") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def plain(value: str) -> str:
    """Descriptions are text or HTML, depending on who wrote them; keep the text."""
    value = value or ""
    if _HTML.search(value):
        parser = _Text()
        parser.feed(value)
        parser.close()
        value = "".join(parser.parts)
    elif "&" in value:
        value = html.unescape(value)
    value = value.replace("\xa0", " ").replace("\r\n", "\n")
    return re.sub(r"\n{3,}", "\n\n", value).strip()


def parse_time(value: str, zone: str | None = None) -> datetime:
    """An RFC 3339 or Graph timestamp. Graph sends seven fractional digits and no offset."""
    value = re.sub(r"(\.\d{6})\d+", r"\1", value.strip()).replace("Z", "+00:00")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(zone) if zone and zone != "UTC" else timezone.utc)
    return parsed
