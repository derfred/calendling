"""Log in to a provider once, on a workstation: prints the account's entry for ACCOUNTS.

Opens the provider's consent page, catches the redirect on a loopback port, and writes nothing to
disk. The scopes are read-only.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import secrets
import sys
import threading
import urllib.parse
import webbrowser

import httpx

PROVIDERS = {
    "google": {
        "auth": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "scope": "https://www.googleapis.com/auth/calendar.readonly",
        "extra": {"access_type": "offline", "prompt": "consent"},
    },
    "outlook": {
        "auth": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize",
        "token": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        "scope": "offline_access Calendars.Read",
        "extra": {"prompt": "select_account"},
    },
}
TIMEOUT_S = 300


def login(args) -> int:
    provider = PROVIDERS[args.provider]
    tenant = urllib.parse.quote(args.tenant, safe="")
    redirect = f"http://localhost:{args.port}/"
    verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(16)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    url = provider["auth"].format(tenant=tenant) + "?" + urllib.parse.urlencode({
        "client_id": args.client_id, "response_type": "code", "redirect_uri": redirect, "scope": provider["scope"],
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256", **provider["extra"]})

    result: dict[str, str] = {}
    done = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            params = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
            # Only the answer to this request counts.
            if params.get("state") != state or not ("code" in params or "error" in params):
                self.send_error(404)
                return
            result.update(params)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab and return to the terminal.")
            done.set()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", args.port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Opening the consent page. If no browser opens, go to:\n\n{url}\n", file=sys.stderr)
    webbrowser.open(url)
    answered = done.wait(TIMEOUT_S)
    server.shutdown()
    if not answered or "code" not in result:
        print(f"No login: {result.get('error_description') or result.get('error') or 'timed out'}", file=sys.stderr)
        return 1

    form = {"grant_type": "authorization_code", "code": result["code"], "redirect_uri": redirect,
            "client_id": args.client_id, "code_verifier": verifier}
    if args.client_secret:
        form["client_secret"] = args.client_secret
    response = httpx.post(provider["token"].format(tenant=tenant), data=form, timeout=30)
    token = response.json().get("refresh_token") if response.status_code == 200 else None
    if not token:
        print(f"No refresh token: HTTP {response.status_code}", file=sys.stderr)
        return 1
    entry = {"id": args.id, "provider": args.provider, "client_id": args.client_id}
    if args.client_secret:
        entry["client_secret"] = args.client_secret
    if args.provider == "outlook":
        entry["tenant"] = args.tenant
    print(json.dumps({**entry, "refresh_token": token}))
    return 0
