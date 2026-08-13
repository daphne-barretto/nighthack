"""Configuration, loaded from the environment / `.env`.

Nothing here has a secret default. If a credential is missing the relevant subsystem
degrades to a disabled state rather than crashing the daemon, so the pipeline can be
exercised end-to-end via replay mode without any Zoom provisioning.

The behaviour knobs are grouped by which of the three response paths they govern,
because that is the distinction that actually determines how the system feels:

* **echo**        — a literal string, posted with no model call at all
* **answer**      — one model turn, no tools, no workspace; the sub-five-second path
* **deliverable** — the full agent with a sandboxed workspace and real tools

and by whether a request was **addressed** to Atrium by name or merely **overheard**.
Addressed requests are unambiguous, so they skip the debounce and the veto window;
overheard ones are guesses, so they are held to a much higher bar.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import AliasChoices, Field, field_validator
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
    # Zoom issues one Secret Token per Marketplace app, and a full deployment
    # needs two (the Zoom App with RTMS, and a chatbot for Team Chat). Without a
    # second secret every webhook from the chatbot app 401s.
    teamchat_webhook_secret: str = Field(default="", alias="ZOOM_TEAMCHAT_WEBHOOK_SECRET")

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

    # --- Agent backend ---------------------------------------------------------
    # Which agent SDK executes tasks: "claude", "copilot", "local", or "auto"
    # (probe in preference order and take the first that starts). "local" is a
    # deterministic no-network backend used by the test suite and offline demos.
    agent_backend: str = Field(default="auto", alias="ATRIUM_AGENT_BACKEND")

    # Claude backend models. Measured: haiku answers in ~1.4s warm, which is what
    # makes the sub-five-second path possible; sonnet does the tool work.
    claude_answer_model: str = Field(default="haiku", alias="ATRIUM_CLAUDE_ANSWER_MODEL")
    claude_agent_model: str = Field(default="sonnet", alias="ATRIUM_CLAUDE_AGENT_MODEL")

    # --- Models ----------------------------------------------------------------
    # The workhorse: runs tools, writes files, produces deliverables.
    model: str = Field(default="claude-sonnet-5", alias="ATRIUM_MODEL")
    # Extracts action items from ambient conversation. Only ever sees text.
    detector_model: str = Field(default="gpt-5-mini", alias="ATRIUM_DETECTOR_MODEL")
    # The sub-five-second path. Falls back to the detector model when unset so a
    # deployment that only configured two models still gets the fast path.
    answer_model: str = Field(default="", alias="ATRIUM_ANSWER_MODEL")

    workspace_root: Path = Field(
        default=REPO_ROOT / "workspaces", alias="ATRIUM_WORKSPACE_ROOT"
    )
    db_path: Path = Field(default=REPO_ROOT / "atrium.db", alias="ATRIUM_DB_PATH")

    # --- Addressing ------------------------------------------------------------
    # Saying the wake word makes a request unambiguous, which is what lets Atrium
    # skip the debounce, the extractor and the veto window all at once.
    wake_words_raw: str = Field(default="atrium", alias="ATRIUM_WAKE_WORDS")
    # Whether to act on requests nobody addressed to Atrium. Turning this off
    # makes the false-positive rate exactly zero at the cost of the magic.
    ambient: bool = Field(default=True, alias="ATRIUM_AMBIENT")
    # Overheard requests below this triage score never reach a model.
    min_ambient_score: float = Field(default=0.4, alias="ATRIUM_MIN_AMBIENT_SCORE")
    # ...and below this extractor confidence they are offered as a one-tap
    # suggestion in the panel instead of being started automatically.
    min_confidence: float = Field(default=0.6, alias="ATRIUM_MIN_CONFIDENCE")
    autorun_confidence: float = Field(default=0.85, alias="ATRIUM_AUTORUN_CONFIDENCE")

    # --- Timing ----------------------------------------------------------------
    # Veto window for an *overheard* request. Addressed requests never wait.
    veto_seconds: int = Field(default=8, alias="ATRIUM_VETO_SECONDS")
    # Debounce before running the extractor over ambient speech.
    quiet_seconds: float = Field(default=2.5, alias="ATRIUM_QUIET_SECONDS")
    max_events_before_detect: int = Field(default=25, alias="ATRIUM_MAX_EVENTS")
    window_size: int = Field(default=60, alias="ATRIUM_WINDOW_SIZE")
    max_concurrent_tasks: int = Field(default=3, alias="ATRIUM_MAX_CONCURRENT_TASKS")
    task_budget_seconds: int = Field(default=240, alias="ATRIUM_TASK_BUDGET_SECONDS")
    # How long the fast answer path may take before it is abandoned. Kept short:
    # past this point the answer has stopped being conversational anyway.
    answer_budget_seconds: int = Field(default=25, alias="ATRIUM_ANSWER_BUDGET_SECONDS")
    approval_timeout_seconds: int = Field(default=120, alias="ATRIUM_APPROVAL_TIMEOUT")
    # An agent that emits no event for this long is wedged. Abort rather than
    # letting it burn the whole task budget in silence.
    stall_timeout_seconds: int = Field(default=90, alias="ATRIUM_STALL_TIMEOUT")

    # --- Capacity --------------------------------------------------------------
    # Pre-created agent sessions kept ready so session setup is off the critical
    # path. 0 disables pre-warming.
    warm_pool_size: int = Field(default=1, alias="ATRIUM_WARM_POOL_SIZE")
    # Per-subscriber bus queue depth. Bounded so a stalled consumer sheds load
    # loudly instead of growing until the process dies.
    bus_queue_size: int = Field(default=512, alias="ATRIUM_BUS_QUEUE_SIZE")

    max_artifact_bytes: int = Field(default=20 * 1024 * 1024, alias="ATRIUM_MAX_ARTIFACT_BYTES")
    # How long a file must stop changing before it is published. Matplotlib
    # writes a PNG incrementally, so publishing on first sight delivers a
    # truncated image — but every millisecond here is delay the meeting sees.
    artifact_settle_seconds: float = Field(default=0.35, alias="ATRIUM_ARTIFACT_SETTLE")
    deskshare_buffer: int = Field(default=4, alias="ATRIUM_DESKSHARE_BUFFER")

    # --- Safety ----------------------------------------------------------------
    # When true, the permission guard actually denies high-risk actions instead of
    # merely logging them. Off only for deliberately unsandboxed experiments.
    enforce_guard: bool = Field(default=True, alias="ATRIUM_ENFORCE_GUARD")
    # Escape hatch: allow high-risk shell even with the guard on. Credential reads
    # stay denied regardless — that one is never worth the convenience.
    allow_risky: bool = Field(default=False, alias="ATRIUM_ALLOW_RISKY")

    # --- Connectors (MCP) ------------------------------------------------------
    # Comma-separated connector ids to attach to agent sessions, e.g.
    # "slack,github,notion". Each still needs its own credentials; unconfigured
    # ones are skipped with a warning rather than failing the task.
    connectors_raw: str = Field(default="", alias="ATRIUM_CONNECTORS")
    # What connector tools may actually DO. The filesystem sandbox protects the
    # laptop; this protects everything beyond it (Slack channels, GitHub repos).
    #   off     — connectors are not attached at all
    #   dry-run — attached, but every call is denied with an explanation the
    #             agent can relay ("dry-run mode"). The demo-safe default: a live
    #             demo must never file a real ticket in a real repo by accident.
    #   live    — calls execute
    connector_mode: str = Field(default="dry-run", alias="ATRIUM_CONNECTOR_MODE")

    slack_bot_token: str = Field(default="", alias="SLACK_BOT_TOKEN")
    slack_team_id: str = Field(default="", alias="SLACK_TEAM_ID")
    notion_api_key: str = Field(default="", alias="NOTION_API_KEY")
    linear_api_key: str = Field(default="", alias="LINEAR_API_KEY")
    jira_url: str = Field(default="", alias="JIRA_URL")
    jira_email: str = Field(default="", alias="JIRA_EMAIL")
    jira_api_token: str = Field(default="", alias="JIRA_API_TOKEN")
    github_mcp_token: str = Field(
        default="",
        validation_alias=AliasChoices("GITHUB_MCP_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN"),
    )
    google_oauth_credentials: str = Field(default="", alias="GOOGLE_OAUTH_CREDENTIALS")

    # ------------------------------------------------------------------
    # Derived views
    # ------------------------------------------------------------------

    @field_validator("min_ambient_score", "min_confidence", "autorun_confidence")
    @classmethod
    def _clamp_unit_interval(cls, value: float) -> float:
        return max(0.0, min(1.0, value))

    @property
    def wake_words(self) -> tuple[str, ...]:
        words = tuple(
            w.strip().lstrip("@").lower()
            for w in self.wake_words_raw.split(",")
            if w.strip().lstrip("@")
        )
        return words or ("atrium",)

    @property
    def connectors(self) -> tuple[str, ...]:
        return tuple(c.strip().lower() for c in self.connectors_raw.split(",") if c.strip())

    @field_validator("connector_mode")
    @classmethod
    def _normalize_connector_mode(cls, value: str) -> str:
        mode = (value or "").strip().lower()
        # An unrecognised value must degrade toward safety, not toward live.
        return mode if mode in ("off", "dry-run", "live") else "dry-run"

    @property
    def fast_answer_model(self) -> str:
        """Model for the sub-five-second path, falling back to the extractor's."""
        return self.answer_model or self.detector_model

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
        # Every chatbot send addresses a channel via user_jid, so a deployment
        # missing the channel JID is not actually usable — reporting it as
        # "configured" while every post silently 500s is worse than off.
        return bool(
            self.zoom_client_id
            and self.zoom_client_secret
            and self.zoom_account_id
            and self.zoom_bot_jid
            and self.zoom_default_channel_jid
        )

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
