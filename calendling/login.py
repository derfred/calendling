"""Log in to a provider: `calendling login` on a workstation, or the web page's /login/ routes.

Both open the provider's consent page and catch the redirect; the CLI on a loopback port, the
web flow on the public /login/callback. The scopes are read-only. The CLI prints the account's
entry for ACCOUNTS; the web flow stores the refresh token, encrypted with TOKEN_KEY, in the
database, where the syncer picks it up.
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

from .sources.base import LoginError, ProviderError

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


def authorize_url(provider: str, client_id: str, redirect_uri: str, tenant: str = "consumers",
                  state: str | None = None, verifier: str | None = None) -> tuple[str, str, str]:
    """The provider's consent page. Returns (url, code_verifier, state); both are made when not given."""
    p = PROVIDERS[provider]
    verifier = verifier or secrets.token_urlsafe(64)
    state = state or secrets.token_urlsafe(16)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    url = p["auth"].format(tenant=urllib.parse.quote(tenant, safe="")) + "?" + urllib.parse.urlencode({
        "client_id": client_id, "response_type": "code", "redirect_uri": redirect_uri, "scope": p["scope"],
        "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256", **p["extra"]})
    return url, verifier, state


async def exchange_code(provider: str, code: str, redirect_uri: str, client_id: str, verifier: str,
                        tenant: str = "consumers", client_secret: str = "",
                        client: httpx.AsyncClient | None = None) -> dict:
    """Trade the redirect's code for tokens. The body holds the refresh_token to keep."""
    p = PROVIDERS[provider]
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
            "client_id": client_id, "code_verifier": verifier}
    if client_secret:
        form["client_secret"] = client_secret
    if client is None:
        async with httpx.AsyncClient(timeout=30) as client:
            return await exchange_code(provider, code, redirect_uri, client_id, verifier,
                                       tenant=tenant, client_secret=client_secret, client=client)
    response = await client.post(p["token"].format(tenant=urllib.parse.quote(tenant, safe="")), data=form)
    if response.status_code != 200:
        try:
            error = response.json().get("error", "")
        except ValueError:
            error = ""
        if error in ("invalid_grant", "invalid_client", "unauthorized_client"):
            raise LoginError(f"the provider refused the login ({error})", response.status_code)
        raise ProviderError(f"the token endpoint: HTTP {response.status_code} {error}".rstrip(), response.status_code)
    return response.json()


def login(args) -> int:
    """`calendling login`: on a workstation, print the account's entry for ACCOUNTS. Writes nothing to disk."""
    redirect = f"http://localhost:{args.port}/"
    url, verifier, state = authorize_url(args.provider, args.client_id, redirect, tenant=args.tenant)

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

    import asyncio

    try:
        body = asyncio.run(exchange_code(args.provider, result["code"], redirect, args.client_id, verifier,
                                         tenant=args.tenant, client_secret=args.client_secret))
    except (LoginError, ProviderError) as e:
        print(f"No refresh token: {e}", file=sys.stderr)
        return 1
    token = body.get("refresh_token")
    if not token:
        print("No refresh token in the answer", file=sys.stderr)
        return 1
    entry = {"id": args.id, "provider": args.provider, "client_id": args.client_id}
    if args.client_secret:
        entry["client_secret"] = args.client_secret
    if args.provider == "outlook":
        entry["tenant"] = args.tenant
    print(json.dumps({**entry, "refresh_token": token}))
    return 0
