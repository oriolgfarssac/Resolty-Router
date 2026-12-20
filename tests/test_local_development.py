"""Local development configuration: env file precedence and the paid inference gate. No network, no real keys."""
import pytest
from fastapi.testclient import TestClient

from config import Settings, load_env_files, parse_env_file
from main import create_app

TOKEN = "t" * 40


def test_parses_dotenv_lines():
    assert parse_env_file('# note\nexport A=1\nB="two words"\nC=\'x=y\'\nD=\n bad line\nE={"k": [1]}\n') == {
        "A": "1", "B": "two words", "C": "x=y", "D": "", "E": '{"k": [1]}'}


def test_development_local_wins_over_env_and_the_process_wins_over_both(tmp_path):
    (tmp_path / ".env").write_text("SUPABASE_URL=https://abcdefghijklmnopqrst.supabase.co\nOPENROUTER_API_KEY=legacy\nONLY_ENV=1\n")
    (tmp_path / ".env.development.local").write_text("SUPABASE_URL=http://127.0.0.1:8000\nOPENROUTER_API_KEY=\nGATEWAY_API_TOKEN=file\n")
    environ = {"GATEWAY_API_TOKEN": "process"}
    assert load_env_files(tmp_path, environ) == [".env.development.local", ".env"]
    assert environ == {"GATEWAY_API_TOKEN": "process", "SUPABASE_URL": "http://127.0.0.1:8000", "OPENROUTER_API_KEY": "", "ONLY_ENV": "1"}


@pytest.mark.parametrize("environ", [{"GATEWAY_ENV": "production"}, {"VERCEL": "1"}, {"GATEWAY_ENV_FILES": "false"}])
def test_env_files_are_never_read_outside_local_development(tmp_path, environ):
    (tmp_path / ".env").write_text("SUPABASE_URL=http://127.0.0.1:8000\n")
    before = dict(environ)
    assert load_env_files(tmp_path, environ) == []
    assert environ == before


def test_a_file_cannot_switch_the_router_to_production(tmp_path):
    (tmp_path / ".env.development.local").write_text("GATEWAY_ENV=production\n")
    with pytest.raises(ValueError, match="local development only"):
        load_env_files(tmp_path, {})


def test_missing_files_are_fine(tmp_path):
    assert load_env_files(tmp_path, {}) == []


@pytest.fixture
def development(monkeypatch):
    monkeypatch.setenv("GATEWAY_ENV", "development")
    monkeypatch.setenv("GATEWAY_API_TOKEN", TOKEN)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    return monkeypatch


def test_paid_inference_is_off_by_default_in_development(development):
    development.delenv("GATEWAY_ALLOW_PAID_INFERENCE", raising=False)
    settings = Settings()
    assert settings.allow_paid_inference is False
    auth = {"Authorization": "Bearer " + TOKEN}
    with TestClient(create_app(settings)) as api:
        assert api.get("/v1/contract", headers=auth).json()["paid_inference"] is False
        assert api.get("/v1/attachments/limits", headers=auth).status_code == 200
        for path in ("/v1/chat/quote", "/v1/chat/completions", "/v1/memory/extract", "/v1/context/summarize", "/v1/route"):
            response = api.post(path, headers=auth, json={})
            assert response.status_code == 403, path
            assert "paid_inference_disabled" in response.text, path
        # Authentication is still checked first.
        assert api.post("/v1/chat/completions", json={}).status_code == 401


def test_paid_inference_can_be_enabled_locally_and_is_required_in_production(development):
    development.setenv("GATEWAY_ALLOW_PAID_INFERENCE", "true")
    assert Settings().allow_paid_inference is True
    development.setenv("GATEWAY_ALLOW_PAID_INFERENCE", "maybe")
    with pytest.raises(ValueError, match="true or false"):
        Settings()
    development.setenv("GATEWAY_ENV", "production")
    development.setenv("GATEWAY_ALLOW_PAID_INFERENCE", "false")
    with pytest.raises(ValueError):
        Settings()
