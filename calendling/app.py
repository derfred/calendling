"""HTTP entry point: the page at /, the JSON API, CalDAV at /dav/ and MCP at /mcp.

The app does no authentication: whoever can reach it can read the user's calendars. Access control
belongs to the infrastructure in front of it (ingress auth, NetworkPolicy), by path:
  /, /api/   people and scripts
  /mcp       agents
  /dav/, /.well-known/caldav   AFFiNE (it sends Basic credentials, which nothing reads)
  /healthz, /readyz   no data
Nothing here writes to a calendar. POST /api/sync reads the sources now instead of later.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Query, Request
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import FileResponse, HTMLResponse, JSONResponse

from . import login as login_flow
from .config import seed as account_seed
from .mcp_server import mcp
from .query import BadRequest, NotFound
from .service import get_service
from .sources import LoginError, ProviderError
from .tokens import TokenBox

log = logging.getLogger(__name__)

PAGE = Path(__file__).parent / "ui.html"
PAGE_HEADERS = {
    "Cache-Control": "no-cache",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                               "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}


def _mcp_app(hosts: list[str]):
    security = (
        TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts,
                                  allowed_origins=[f"https://{h}" for h in hosts] + ["https://claude.ai"])
        if hosts
        else TransportSecuritySettings(enable_dns_rebinding_protection=False)
    )
    return mcp.streamable_http_app(streamable_http_path="/mcp", transport_security=security,
                                   stateless_http=True, host="0.0.0.0")


@asynccontextmanager
async def lifespan(app: FastAPI):
    sync = asyncio.create_task(get_service().syncer.run_forever())
    try:
        async with mcp.session_manager.run():
            yield
    finally:
        sync.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sync
        get_service().store.close()


def create_app() -> FastAPI:
    service = get_service()  # opens (and migrates) the database: a server that cannot use it does not start
    mcp_app = _mcp_app(service.settings.mcp_allowed_hosts)
    app = FastAPI(title="Calendling", lifespan=lifespan)

    @app.exception_handler(BadRequest)
    @app.exception_handler(NotFound)
    async def refuse(request: Request, e: Exception):
        return JSONResponse({"detail": str(e)}, 404 if isinstance(e, NotFound) else 400)

    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        """The process is alive."""
        return {"ok": True}

    @app.get("/readyz", include_in_schema=False)
    def readyz():
        """The database answers. Not the providers: what was read before is served regardless."""
        try:
            service.store.ping()
        except Exception as e:
            log.warning("database unavailable", extra={"error": str(e)})
            return JSONResponse({"ok": False}, 503)
        return {"ok": True}

    @app.get("/", include_in_schema=False)
    async def page():
        return FileResponse(PAGE, headers=PAGE_HEADERS)

    @app.get("/api/calendars")
    def calendars():
        return {"calendars": service.calendar.calendars()}

    @app.get("/api/events")
    def events(start: str | None = Query(None, alias="from"), end: str | None = Query(None, alias="to"),
               calendar: str | None = None, q: str | None = None, include_declined: bool = False, merge: bool = True):
        """Events overlapping a range (default: 7 days from today), earliest first. A bare date as
        `to` includes that day. merge=false lists every calendar's copy of a meeting."""
        return service.calendar.events(start, end, calendar, q, include_declined, merge)

    @app.get("/api/events/{event_id}")
    def event(event_id: str):
        return service.calendar.event(event_id)

    @app.get("/api/free-busy")
    def free_busy(start: str | None = Query(None, alias="from"), end: str | None = Query(None, alias="to"),
                  calendar: str | None = None, day_start: str = "09:00", day_end: str = "18:00", min_minutes: int = 30):
        return service.calendar.free_busy(start, end, calendar, day_start, day_end, min_minutes)

    @app.get("/api/status")
    def status():
        """200 if every calendar is current, 503 with the reasons if not."""
        body = service.calendar.status()
        return JSONResponse(body, 200 if body["ok"] else 503)

    @app.post("/api/sync", status_code=202)
    async def sync():
        return {"requested": service.syncer.request()}

    # --- web login --------------------------------------------------------------------------
    # /login/ is not under /api/: internally only the page's external route reaches it, behind
    # the same auth proxy as /. The state is a TOKEN_KEY-encrypted blob holding the account,
    # the PKCE verifier and an expiry, so no pending-login row is needed; the provider's code
    # is single-use. Only accounts already in the config can be logged in here.
    LOGIN_TTL_S = 300

    def _login_account(account_id: object):
        if service.syncer.config_error:
            raise BadRequest(service.syncer.config_error)
        account = next((a for a in service.syncer.accounts if a.id == account_id), None)
        if account is None:
            raise NotFound(f"no account {account_id!r}")
        if account.provider not in login_flow.PROVIDERS:
            raise BadRequest(f"a {account.provider} account has no web login")
        return account

    @app.post("/login/start")
    async def login_start(request: Request):
        try:
            body = await request.json()
        except ValueError:
            raise BadRequest('expected JSON like {"account_id": "work"}') from None
        account = _login_account(body.get("account_id") if isinstance(body, dict) else None)
        if not service.settings.public_url:
            raise BadRequest("PUBLIC_URL is not set: the web login needs the page's public address")
        # The verifier travels inside the sealed state, never in the URL.
        verifier = secrets.token_urlsafe(64)
        state = TokenBox(service.settings.token_key).seal(json.dumps({
            "account_id": account.id, "nonce": secrets.token_urlsafe(16),
            "verifier": verifier, "exp": time.time() + LOGIN_TTL_S,
        }))
        url, _, _ = login_flow.authorize_url(
            account.provider, account.secrets["client_id"],
            f"{service.settings.public_url}/login/callback",
            tenant=account.secrets.get("tenant") or "consumers", state=state, verifier=verifier)
        return {"url": url}

    @app.get("/login/callback")
    async def login_callback(code: str | None = None, state: str | None = None, error: str | None = None,
                             error_description: str | None = None):
        def page(text: str, status: int = 200) -> HTMLResponse:
            return HTMLResponse(f"<p>{text}</p>", status_code=status)

        if error:
            return page(f"Login failed: {html.escape(error_description or error)}", 400)
        blob = TokenBox(service.settings.token_key).open(state or "")
        try:
            data = json.loads(blob or "")
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if not data:
            return page("Unknown login. Start again from the calendar page.", 400)
        if data.get("exp", 0) < time.time():
            return page("This login request expired. Start again from the calendar page.", 400)
        try:
            account = _login_account(data.get("account_id"))
        except (BadRequest, NotFound) as e:
            return page(html.escape(str(e)), 400)
        try:
            body = await login_flow.exchange_code(
                account.provider, code or "", f"{service.settings.public_url}/login/callback",
                account.secrets["client_id"], data.get("verifier") or "",
                tenant=account.secrets.get("tenant") or "consumers",
                client_secret=account.secrets.get("client_secret", ""))
        except (LoginError, ProviderError) as e:
            return page(f"Login failed: {html.escape(str(e))}", 400)
        token = body.get("refresh_token")
        if not token:
            return page("The provider sent no refresh token.", 400)
        box = TokenBox(service.settings.token_key)
        await asyncio.to_thread(service.store.save_token, account.id, account_seed(account), box.seal(token))
        service.syncer.request()  # read the sources with the new login now
        log.info("web login stored", extra={"account": account.id})
        return page("Done. You can close this tab and return to the calendar page.")

    service.caldav.install(app)
    app.mount("/", mcp_app)
    return app
