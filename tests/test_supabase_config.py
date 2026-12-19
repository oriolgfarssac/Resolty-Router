"""Ledger project checks for Supabase Cloud and self-hosted Supabase. Pure unit tests: no network, no real keys."""
import base64
import json

import pytest

from config import Settings, canonical_origin, supabase_problem

CLOUD = "https://abcdefghijklmnopqrst.supabase.co"
SELF_HOSTED = "https://api.example.test"
LOCAL = "http://127.0.0.1:8000"


def jwt(**claims):
    """A structurally valid, unsigned legacy key fixture. The Router never verifies it; Supabase does."""
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'HS256', 'typ': 'JWT'})}.{part(claims)}.signature"


@pytest.mark.parametrize("url,key", [
    (CLOUD, "sb_secret_fixture"),
    (CLOUD, jwt(iss="supabase", ref="abcdefghijklmnopqrst", role="service_role")),
    (SELF_HOSTED, jwt(iss="supabase", role="service_role")),
    (SELF_HOSTED, "sb_secret_fixture"),
    (LOCAL, jwt(iss="supabase", role="service_role")),
    (LOCAL, jwt(iss="supabase-demo", role="service_role")),
    ("", ""),
])
def test_accepts_matching_cloud_and_self_hosted_projects(url, key):
    assert supabase_problem(url, key) is None


@pytest.mark.parametrize("url,key,reason", [
    (SELF_HOSTED, jwt(iss="supabase", ref="abcdefghijklmnopqrst", role="service_role"), "Supabase Cloud key"),
    (CLOUD, jwt(iss="supabase", ref="zzzzzzzzzzzzzzzzzzzz", role="service_role"), "different Supabase Cloud project"),
    (SELF_HOSTED, jwt(iss="supabase", role="anon"), "service_role key"),
    (SELF_HOSTED, "sb_publishable_fixture", "publishable key"),
    (SELF_HOSTED, jwt(iss="supabase-demo", role="service_role"), "demo key"),
    (CLOUD, jwt(iss="supabase-demo", role="service_role"), "demo key"),
    ("http://api.example.test", "sb_secret_fixture", "HTTPS"),
    (SELF_HOSTED + "/rest/v1", "sb_secret_fixture", "origin"),
    (SELF_HOSTED, "not-a-key", "not a Supabase API key"),
])
def test_refuses_mixed_unsafe_or_malformed_settings(url, key, reason):
    assert reason in supabase_problem(url, key)


def test_settings_refuse_a_cloud_key_on_a_self_hosted_url(monkeypatch):
    monkeypatch.setenv("GATEWAY_ENV", "development")
    monkeypatch.setenv("SUPABASE_URL", SELF_HOSTED)
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", jwt(iss="supabase", ref="abcdefghijklmnopqrst", role="service_role"))
    with pytest.raises(ValueError, match="Supabase Cloud key"):
        Settings()


def test_contract_reports_the_ledger_origin(monkeypatch):
    from fastapi.testclient import TestClient
    from main import create_app
    token = "t" * 40
    monkeypatch.setenv("GATEWAY_ENV", "development")
    monkeypatch.setenv("GATEWAY_API_TOKEN", token)
    monkeypatch.setenv("SUPABASE_URL", SELF_HOSTED)
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "sb_secret_fixture")
    with TestClient(create_app(Settings())) as api:
        contract = api.get("/v1/contract", headers={"Authorization": "Bearer " + token}).json()
    assert contract["ledger_origin"] == SELF_HOSTED


@pytest.mark.parametrize("url,origin", [
    ("https://API.Example.test", "https://api.example.test"),
    ("https://api.example.test:443", "https://api.example.test"),
    ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
    ("http://[::1]:8000", "http://[::1]:8000"),
])
def test_ledger_origin_matches_the_apps_spelling(url, origin):
    assert canonical_origin(url) == origin
