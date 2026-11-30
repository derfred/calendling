"""Reading the accounts into the store, on a timer and on request."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime

import httpx

from .config import Account, ConfigError, Settings
from .model import Window, calendar_id
from .sources import ProviderError, open_source
from .store import Store
from .tokens import TokenBox

log = logging.getLogger(__name__)

# An account that takes longer than this is given up on until the next sync.
ACCOUNT_TIMEOUT_S = 300
# A requested sync this soon after the last one does nothing.
MIN_INTERVAL_S = 30


class Syncer:
    def __init__(self, settings: Settings, store: Store, open_source=open_source):
        self.settings = settings
        self.store = store
        self.config_error: str | None = None
        self.accounts: list[Account] = []
        self.running = False
        self._open_source = open_source
        self._wake = asyncio.Event()
        self._last = 0.0
        try:
            self.accounts = settings.accounts()
            if not self.accounts:
                self.config_error = "ACCOUNTS is not set"
        except ConfigError as e:
            self.config_error = str(e)
        if self.config_error:
            # What was synced before stays readable, so nothing is forgotten here.
            log.error("accounts unusable", extra={"error": self.config_error})
        else:
            store.set_accounts([(a.id, a.provider, a.name) for a in self.accounts], time.time())

    def request(self) -> bool:
        """Ask for a sync now. False: one is running or has just run."""
        if self.config_error or self.running or time.time() - self._last < MIN_INTERVAL_S:
            return False
        self._wake.set()
        return True

    async def run_forever(self) -> None:
        if self.config_error:
            return
        while True:
            try:
                await self.sync()
            except Exception:
                log.exception("sync failed")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), self.settings.sync_interval_s)
            except TimeoutError:
                pass

    async def sync(self) -> None:
        """Read every account once. Failures are recorded on the account or calendar, not raised."""
        self.running = True
        try:
            now = datetime.now(self.settings.tz)
            window = Window.around(now, self.settings.past_days, self.settings.future_days)
            async with httpx.AsyncClient(timeout=self.settings.http_timeout_s) as client:
                await asyncio.gather(*(self._account(a, client, window) for a in self.accounts))
            await asyncio.to_thread(self.store.prune, window.start.timestamp())
        finally:
            self._last = time.time()
            self.running = False

    async def _account(self, account: Account, client: httpx.AsyncClient, window: Window) -> None:
        started = time.time()
        try:
            async with asyncio.timeout(ACCOUNT_TIMEOUT_S):
                failed = await self._read(account, client, window)
            error = f"{failed} calendar(s) failed" if failed else None
        except TimeoutError:
            error = f"gave up after {ACCOUNT_TIMEOUT_S} s"
            log.warning("account failed", extra={"account": account.id, "error": error})
        except ProviderError as e:
            error = str(e)
            log.warning("account failed", extra={"account": account.id, "error": error, "error_type": type(e).__name__})
        except Exception as e:
            error = f"unexpected {type(e).__name__}"
            log.exception("account failed", extra={"account": account.id})
        await asyncio.to_thread(self.store.account_result, account.id, time.time(), error)
        if error is None:
            log.info("account synced", extra={"account": account.id, "duration_s": round(time.time() - started, 3)})

    async def _read(self, account: Account, client: httpx.AsyncClient, window: Window) -> int:
        source = self._open_source(account, self.settings, client, lambda: self._load(account),
                                   lambda token: self._save(account, token))
        calendars = await source.calendars()
        if not calendars:
            # Never a reason to drop the calendars there were.
            raise ProviderError("the account has no calendars")
        await asyncio.to_thread(self.store.set_calendars, account.id, calendars, time.time())
        failed = 0
        for calendar in calendars:
            cid = calendar_id(account.id, calendar.external_id)
            try:
                fetched = await source.fetch(calendar, window)
                stats = await asyncio.to_thread(self.store.apply, cid, fetched, window, self.settings.tz, time.time())
            except (ProviderError, httpx.HTTPError) as e:
                error = str(e)
                log.warning("calendar failed", extra={"account": account.id, "calendar": cid, "error": error})
            except Exception as e:
                error = f"unexpected {type(e).__name__}"
                log.exception("calendar failed", extra={"account": account.id, "calendar": cid})
            else:
                log.info("calendar synced", extra={"account": account.id, "calendar": cid,
                                                   "problems": len(fetched.problems), **stats})
                continue
            failed += 1
            await asyncio.to_thread(self.store.calendar_failed, cid, time.time(), error)
        return failed

    # --- rotated refresh tokens -------------------------------------------------------------
    # The configured token is the seed. The newest rotated one is stored with it, and used until
    # the seed changes, i.e. until someone logs in again.

    def _load(self, account: Account) -> str | None:
        row = self.store.token(account.id)
        if not row or row["seed"] != _seed(account):
            return None
        return TokenBox(self.settings.token_key).open(row["token"])

    def _save(self, account: Account, token: str) -> None:
        self.store.save_token(account.id, _seed(account), TokenBox(self.settings.token_key).seal(token))


def _seed(account: Account) -> str:
    return hashlib.sha256(account.secrets["refresh_token"].encode()).hexdigest()
