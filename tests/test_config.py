"""ACCOUNTS, ACCOUNTS<digits> and the account schema."""

import pytest

from calendling.config import Account, ConfigError, Settings, parse_accounts, parse_accounts_env, seed

OUTLOOK = '{"id":"o","provider":"outlook","client_id":"c"}'


def settings(**kwargs):
    base = dict(accounts_json="", accounts_singles={}, token_key="k", database_url="",
                timezone="Europe/Berlin", mcp_allowed_hosts=[])
    return Settings(**(base | kwargs))


def test_accounts_env_merges_and_singles_win():
    env = {
        "ACCOUNTS": f'[{OUTLOOK},{{"id":"b","provider":"icloud","username":"u","app_password":"p"}}]',
        "ACCOUNTS1": '{"id":"o","provider":"outlook","client_id":"c2","tenant":"organizations"}',
        "ACCOUNTS2": '{"id":"c","provider":"google","client_id":"g2","client_secret":"s"}',
        "ACCOUNTS10": '{"id":"c","provider":"google","client_id":"g10","client_secret":"s"}',
    }
    accounts = {a.id: a for a in parse_accounts_env(env)}
    assert accounts["o"].secrets == {"client_id": "c2", "tenant": "organizations"}  # ACCOUNTS1 wins
    assert accounts["c"].secrets["client_id"] == "g10"  # among singles, the higher number wins
    assert accounts["b"].provider == "icloud"  # untouched


def test_single_var_must_be_one_object():
    with pytest.raises(ConfigError, match="ACCOUNTS1 must be a single JSON object"):
        parse_accounts_env({"ACCOUNTS1": f"[{OUTLOOK}]"})
    with pytest.raises(ConfigError, match="ACCOUNTS1 is not valid JSON"):
        parse_accounts_env({"ACCOUNTS1": "{oops"})


def test_duplicate_inside_accounts_still_errors():
    with pytest.raises(ConfigError, match="listed twice"):
        parse_accounts(f"[{OUTLOOK},{OUTLOOK}]")


def test_refresh_token_is_optional_for_oauth_but_validated():
    assert parse_accounts_env({"ACCOUNTS1": OUTLOOK})[0].secrets == {"client_id": "c"}
    with pytest.raises(ConfigError, match="refresh_token"):
        parse_accounts_env({"ACCOUNTS1": '{"id":"o","provider":"outlook","client_id":"c","refresh_token":""}'})
    with pytest.raises(ConfigError, match="missing client_id"):
        parse_accounts_env({"ACCOUNTS1": '{"id":"o","provider":"outlook"}'})


def test_seed_tracks_the_configured_token():
    with_token = Account("o", "outlook", "o", {"client_id": "c", "refresh_token": "r"})
    without = Account("o", "outlook", "o", {"client_id": "c"})
    assert seed(with_token) != seed(without) and seed(without) == ""


def test_token_key_required_for_outlook_and_web_logins():
    with pytest.raises(ConfigError, match="TOKEN_KEY"):
        settings(accounts_json=f"[{OUTLOOK}]", token_key="").accounts()
    with pytest.raises(ConfigError, match="TOKEN_KEY"):
        settings(accounts_singles={"ACCOUNTS1": '{"id":"g","provider":"google","client_id":"c","client_secret":"s"}'},
                 token_key="").accounts()
    # A Google account with a configured token needs no key, as before.
    assert settings(accounts_singles={"ACCOUNTS1": '{"id":"g","provider":"google","client_id":"c","client_secret":"s","refresh_token":"r"}'}).accounts()


def test_public_url():
    assert settings(mcp_allowed_hosts=["cal.example.com", "calendling"]).public_url == "https://cal.example.com"
    assert settings().public_url == ""
    import os
    os.environ["PUBLIC_URL"] = "https://page.example.org/"
    try:
        assert settings().public_url == "https://page.example.org"
    finally:
        del os.environ["PUBLIC_URL"]
