from __future__ import annotations

from atrium.settings import Settings

# ---------------------------------------------------------------------------
# Copilot service-account auth
# ---------------------------------------------------------------------------


def _settings(**kwargs) -> Settings:
    # `_env_file=None` keeps a developer's local .env from leaking into assertions.
    return Settings(_env_file=None, **kwargs)


def test_no_token_defers_to_cli_login():
    assert _settings().copilot_auth_kwargs() == {}


def test_token_pins_client_to_service_account():
    kwargs = _settings(COPILOT_GITHUB_TOKEN="ghp_service").copilot_auth_kwargs()
    assert kwargs == {"github_token": "ghp_service", "use_logged_in_user": False}


def test_generic_github_token_is_accepted_as_fallback(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_fallback")
    assert _settings().copilot_auth_kwargs()["github_token"] == "ghp_fallback"


def test_copilot_token_wins_over_generic_token(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_fallback")
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "ghp_service")
    assert _settings().copilot_auth_kwargs()["github_token"] == "ghp_service"
