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
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Query, Request
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import FileResponse, JSONResponse

from .mcp_server import mcp
from .query import BadRequest, NotFound
from .service import get_service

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

    service.caldav.install(app)
    app.mount("/", mcp_app)
    return app
