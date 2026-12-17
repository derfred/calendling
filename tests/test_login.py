"""The web login: /login/start builds the consent URL, /login/callback stores the token."""

import json
import time
from urllib.parse import parse_qs, urlparse

from calendling.config import seed
from calendling.tokens import TokenBox


def start(client, account_id="work"):
    return client.post("/login/start", json={"account_id": account_id})


def test_login_start_builds_the_consent_url(world, client, monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "https://cal.example.com")
    r = start(client)
    assert r.status_code == 200, r.text
    q = parse_qs(urlparse(r.json()["url"]).query)
    assert urlparse(r.json()["url"]).netloc == "login.microsoftonline.com"
    assert q["redirect_uri"] == ["https://cal.example.com/login/callback"]
    assert q["scope"] == ["offline_access Calendars.Read"]
    assert q["code_challenge_method"] == ["S256"]
    blob = json.loads(TokenBox("k").open(q["state"][0]))
    assert blob["account_id"] == "work" and blob["verifier"] and blob["exp"] > time.time()


def test_login_start_rejects_unknown_and_password_accounts(world, client, monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "https://cal.example.com")
    assert start(client, "nope").status_code == 404
    assert start(client, "home").status_code == 400  # icloud has no web login
    assert client.post("/login/start", content=b"not json").status_code == 400


def test_login_callback_stores_the_sealed_token(world, client, monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "https://cal.example.com")
    state = TokenBox("k").seal(json.dumps(
        {"account_id": "work", "nonce": "n", "verifier": "v", "exp": time.time() + 60}))

    async def fake_exchange(provider, code, redirect_uri, client_id, verifier, tenant="consumers", client_secret=""):
        assert (code, verifier, redirect_uri) == ("the-code", "v", "https://cal.example.com/login/callback")
        return {"refresh_token": "new-token", "access_token": "a"}

    monkeypatch.setattr("calendling.login.exchange_code", fake_exchange)
    r = client.get("/login/callback", params={"code": "the-code", "state": state})
    assert r.status_code == 200, r.text
    row = world.store.token("work")
    account = next(a for a in world.service.syncer.accounts if a.id == "work")
    assert row["seed"] == seed(account)
    assert TokenBox("k").open(row["token"]) == "new-token"


def test_login_callback_rejects_bad_or_expired_state(world, client, monkeypatch):
    monkeypatch.setattr("calendling.login.exchange_code", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    assert client.get("/login/callback", params={"code": "x", "state": "garbage"}).status_code == 400
    expired = TokenBox("k").seal(json.dumps({"account_id": "work", "verifier": "v", "exp": time.time() - 1}))
    assert client.get("/login/callback", params={"code": "x", "state": expired}).status_code == 400
    assert client.get("/login/callback", params={"error": "access_denied",
                                                 "error_description": "no"}).status_code == 400


async def test_authorize_url_and_exchange_share_the_cli():
    import httpx

    from calendling import login

    url, verifier, state = login.authorize_url("google", "cid", "http://localhost:8765/")
    q = parse_qs(urlparse(url).query)
    assert q["state"] == [state] and q["redirect_uri"] == ["http://localhost:8765/"]
    assert q["scope"] == ["https://www.googleapis.com/auth/calendar.readonly"]

    def handler(request):
        assert request.url.host == "oauth2.googleapis.com"
        assert b"code=the-code" in request.content and b"code_verifier=" in request.content
        return httpx.Response(200, json={"refresh_token": "rt", "access_token": "at"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        body = await login.exchange_code("google", "the-code", "http://localhost:8765/", "cid", verifier, client=client)
    assert body["refresh_token"] == "rt"
