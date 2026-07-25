"""Configuration, loaded from the environment / `.env`.

Nothing here has a secret default. If a credential is missing the relevant subsystem
degrades to a disabled state rather than crashing the daemon, so the pipeline can be
exercised end-to-end via replay mode without any Zoom provisioning.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --- Zoom RTMS (read path) -------------------------------------------------
    zm_rtms_client: str = Field(default="", alias="ZM_RTMS_CLIENT")
    zm_rtms_secret: str = Field(default="", alias="ZM_RTMS_SECRET")
    zm_rtms_webhook_secret: str = Field(default="", alias="ZM_RTMS_WEBHOOK_SECRET")

    # --- Zoom OAuth (Team Chat write path) -------------------------------------
    zoom_account_id: str = Field(default="", alias="ZOOM_ACCOUNT_ID")
    zoom_client_id: str = Field(default="", alias="ZOOM_CLIENT_ID")
    zoom_client_secret: str = Field(default="", alias="ZOOM_CLIENT_SECRET")
    zoom_bot_jid: str = Field(default="", alias="ZOOM_BOT_JID")
    zoom_default_channel_jid: str = Field(default="", alias="ZOOM_DEFAULT_CHANNEL_JID")

    # --- Web server ------------------------------------------------------------
    host: str = Field(default="0.0.0.0", alias="ATRIUM_HOST")
    port: int = Field(default=8080, alias="ATRIUM_PORT")
    public_url: str = Field(default="http://localhost:8080", alias="ATRIUM_PUBLIC_URL")

    # --- Copilot auth ----------------------------------------------------------
    # Lets the daemon run as one fixed Copilot account instead of whichever user happens
    # to be logged into the host. Collaborators reach the agent through Zoom, so only
    # this process ever authenticates. Unset falls back to the machine's CLI login.
    github_token: str = Field(
        default="",
        validation_alias=AliasChoices("COPILOT_GITHUB_TOKEN", "GITHUB_TOKEN"),
    )

    # --- Skills ----------------------------------------------------------------
    # Optional. Unset simply means the agent drafts the message as a file instead of
    # posting it, so a demo works with no Slack workspace at all.
    slack_webhook_url: str = Field(default="", alias="SLACK_WEBHOOK_URL")

    # --- Agent -----------------------------------------------------------------
    model: str = Field(default="claude-sonnet-5", alias="ATRIUM_MODEL")
    detector_model: str = Field(default="gpt-5-mini", alias="ATRIUM_DETECTOR_MODEL")
    workspace_root: Path = Field(
        default=REPO_ROOT / "workspaces", alias="ATRIUM_WORKSPACE_ROOT"
    )
    db_path: Path = Field(default=REPO_ROOT / "atrium.db", alias="ATRIUM_DB_PATH")

    # --- Behaviour tuning ------------------------------------------------------
    veto_seconds: int = Field(default=30, alias="ATRIUM_VETO_SECONDS")
    quiet_seconds: float = Field(default=8.0, alias="ATRIUM_QUIET_SECONDS")
    max_events_before_detect: int = Field(default=25, alias="ATRIUM_MAX_EVENTS")
    window_size: int = Field(default=60, alias="ATRIUM_WINDOW_SIZE")
    min_confidence: float = Field(default=0.6, alias="ATRIUM_MIN_CONFIDENCE")
    max_concurrent_tasks: int = Field(default=3, alias="ATRIUM_MAX_CONCURRENT_TASKS")
    task_budget_seconds: int = Field(default=900, alias="ATRIUM_TASK_BUDGET_SECONDS")
    approval_timeout_seconds: int = Field(default=120, alias="ATRIUM_APPROVAL_TIMEOUT")
    max_artifact_bytes: int = Field(default=20 * 1024 * 1024, alias="ATRIUM_MAX_ARTIFACT_BYTES")
    deskshare_buffer: int = Field(default=4, alias="ATRIUM_DESKSHARE_BUFFER")

    def copilot_auth_kwargs(self) -> dict[str, object]:
        """Keyword arguments pinning :class:`CopilotClient` to the service account.

        Returns an empty dict when no token is configured so local development keeps
        using the developer's own `copilot` CLI login.
        """
        if not self.github_token:
            return {}
        return {"github_token": self.github_token, "use_logged_in_user": False}

    @property
    def team_chat_enabled(self) -> bool:
        return bool(self.zoom_client_id and self.zoom_client_secret and self.zoom_account_id)

    @property
    def rtms_enabled(self) -> bool:
        return bool(self.zm_rtms_client and self.zm_rtms_secret)

    def artifact_url(self, task_id: str, filename: str) -> str:
        return f"{self.public_url.rstrip('/')}/artifacts/{task_id}/{filename}"


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def reset_settings() -> None:
    """Test hook — forces the next :func:`get_settings` call to re-read the env."""
    global _settings
    _settings = None
