"""calendling serve | sync | login"""

from __future__ import annotations

import argparse
import asyncio
import sys

from . import logs


def main() -> None:
    parser = argparse.ArgumentParser(prog="calendling")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="run the HTTP server and the sync")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8000)
    sub.add_parser("sync", help="read every account once and print the status")
    login = sub.add_parser("login", help="log in to Google or Outlook and print the account's entry for ACCOUNTS")
    login.add_argument("provider", choices=["google", "outlook"])
    login.add_argument("--id", required=True, help="the account's id, e.g. work")
    login.add_argument("--client-id", required=True)
    login.add_argument("--client-secret", default="", help="required for Google; omit for an Entra public client")
    login.add_argument("--tenant", default="consumers", help="Outlook: consumers, organizations, common or a tenant id")
    login.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    if args.cmd == "login":
        from .login import login as run_login

        sys.exit(run_login(args))
    logs.setup()
    if args.cmd == "sync":
        sys.exit(_sync())

    import uvicorn

    # log_config=None: keep our JSON handler instead of uvicorn's own format.
    uvicorn.run("calendling.app:create_app", factory=True, host=args.host, port=args.port,
                proxy_headers=True, log_config=None)


def _sync() -> int:
    import json

    from .service import get_service

    service = get_service()
    if not service.syncer.config_error:
        asyncio.run(service.syncer.sync())
    status = service.calendar.status()
    print(json.dumps(status, indent=2, ensure_ascii=False))
    return 0 if status["ok"] else 1
