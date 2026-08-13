"""What the agent is allowed to do.

Atrium runs agents on a laptop, unattended, on behalf of whoever happens to be
talking in a meeting. The previous implementation classified every action by
risk and then threw the classification away — `on_permission_request` returned
approve-once unconditionally, so an overheard sentence could in principle reach
`sudo`, `rm -rf`, `~/.ssh`, or `git push`. This module is that classification
with the return statement wired up.

The policy is deliberately asymmetric:

* **Inside the task's own workspace** — unattended and instant. That is the whole
  point of giving each task a sandbox, and stopping to ask permission would
  reintroduce exactly the human bottleneck Atrium exists to remove.
* **Outside it** — denied, with a reason that gets shown in the panel.
* **Credentials** — denied always, including under ``allow_risky``. There is no
  meeting request whose correct answer involves reading someone's ``.env``.

Denial is not an error. The agent is told why, and it is expected to route
around the refusal — write inside the workspace instead — rather than fail.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from .backends.base import GuardDecision

log = logging.getLogger(__name__)

__all__ = ["Guard", "GuardDecision", "build_guard"]


# Shell constructs that are dangerous wherever they run. Ordered roughly by how
# much damage they do, since the first match is what gets reported.
_DANGEROUS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\brm\s+(?:-[a-zA-Z]*[rf][a-zA-Z]*\s+)+"), "recursive delete"),
    (re.compile(r"\b(?:sudo|doas|su)\b"), "privilege escalation"),
    (re.compile(r"\b(?:mkfs|fdisk|diskutil|newfs)\b"), "disk operation"),
    (re.compile(r"\bdd\b[^|;&]*\bof="), "raw disk write"),
    (re.compile(r":\(\)\s*\{.*\}\s*;?\s*:"), "fork bomb"),
    (re.compile(r"\bchmod\s+(?:-[a-zA-Z]+\s+)*777\b"), "world-writable permissions"),
    (re.compile(r"\b(?:curl|wget)\b[^|]*\|\s*(?:ba|z|k|)sh\b"), "pipe-to-shell"),
    (re.compile(r"\bgit\s+push\b"), "push to a remote"),
    (re.compile(r"\bgit\s+(?:reset\s+--hard|clean\s+-[a-zA-Z]*f)"), "destructive git"),
    (re.compile(r"\b(?:ssh|scp|rsync)\b"), "remote host access"),
    (re.compile(r"\b(?:npm|pnpm|yarn)\s+publish\b"), "package publish"),
    (re.compile(r"\btwine\s+upload\b"), "package publish"),
    (re.compile(r"\b(?:shutdown|reboot|halt|poweroff)\b"), "host power control"),
    (re.compile(r"\b(?:killall|pkill)\b"), "broad process kill"),
    (re.compile(r"\b(?:gh|aws|gcloud|az)\s+\w+"), "cloud CLI mutation"),
    (re.compile(r"\bcrontab\b"), "scheduled job"),
    (re.compile(r"\bdefaults\s+write\b"), "system settings write"),
)

# Credential material. Denied for read and write, always, no override.
_SECRET_PATH = re.compile(
    # Boundary allows start-of-string, a path separator, or shell whitespace, so
    # both "/home/u/.env" and a bare `cat .env` are caught.
    r"(?:^|[\s/=:'\"~])(?:"
    r"\.env(?:\.[\w-]+)?|"
    r"\.git-credentials|\.netrc|\.npmrc|\.pypirc|"
    r"id_rsa|id_ed25519|id_ecdsa|id_dsa|"
    r"\.ssh/|\.aws/|\.gnupg/|\.kube/|"
    r"\.config/gh/|\.copilot/|\.claude/|\.anthropic/|"
    r"credentials(?:\.json)?|secrets?(?:\.(?:json|ya?ml|toml))?"
    r")",
    re.IGNORECASE,
)

# Absolute-path redirect targets in a shell command: `> /some/path`.
_REDIRECT = re.compile(r"(?:^|[^0-9<>])>{1,2}\s*(/[^\s;|&)]+)")

# `cd /elsewhere` — leaving the sandbox before doing anything else.
_CD_ABSOLUTE = re.compile(r"\bcd\s+(/[^\s;|&)]+)")

# Written to freely: they are process-local sinks, not the filesystem.
_ALWAYS_WRITABLE = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty")

# Tool argument keys that name a filesystem path, per tool family.
_PATH_KEYS = ("file_path", "path", "notebook_path", "target_file")


@dataclass(slots=True)
class Guard:
    """Callable policy: ``guard(tool_name, tool_input) -> GuardDecision``."""

    workspace: Path
    enforce: bool = True
    allow_risky: bool = False
    # What connector (MCP) tools may do: "off" | "dry-run" | "live". The
    # filesystem rules protect the laptop; this protects everything beyond it.
    connector_mode: str = "dry-run"
    # Symlink-resolved workspace root, computed once. Declared so `slots=True`
    # reserves a slot for it.
    _root: Path = field(init=False, repr=False, compare=False, default=Path("."))

    def __post_init__(self) -> None:
        try:
            self._root = self.workspace.resolve()
        except OSError:  # pragma: no cover - unresolvable cwd
            self._root = self.workspace

    # -- helpers ------------------------------------------------------------

    def _inside(self, raw: str) -> bool:
        """True when *raw* resolves to something within the task workspace.

        Resolves symlinks first, so a link planted inside the workspace cannot
        be used to reach outside it.
        """
        if not raw:
            return False
        try:
            candidate = Path(raw).expanduser()
            if not candidate.is_absolute():
                candidate = self._root / candidate
            candidate.resolve().relative_to(self._root)
        except (ValueError, OSError):
            return False
        return True

    def _deny(self, reason: str) -> GuardDecision:
        if not self.enforce:
            log.warning("guard would deny (%s) but enforcement is off", reason)
            return GuardDecision.yes()
        return GuardDecision.no(reason)

    # -- policy -------------------------------------------------------------

    def __call__(self, tool_name: str, tool_input: dict) -> GuardDecision:
        name = (tool_name or "").lower()
        payload = tool_input if isinstance(tool_input, dict) else {}

        # Connector tools reach OUTSIDE the machine — Slack channels, GitHub
        # repos, calendars. The sandbox does not apply out there, so they get
        # their own gate. In dry-run (the default) the denial reason tells the
        # agent why, so it can say "connector is in dry-run mode" instead of
        # silently failing or, worse, silently posting.
        if name.startswith("mcp__"):
            if self.connector_mode == "live":
                return GuardDecision.yes()
            return self._deny(
                f"connector call {tool_name} blocked — connector mode is "
                f"'{self.connector_mode}'. Say what you WOULD have done instead."
            )

        if name in ("bash", "shell", "run_command", "bashoutput"):
            return self._check_shell(str(payload.get("command", "")))

        if name in ("write", "edit", "multiedit", "notebookedit", "create_file", "str_replace"):
            return self._check_path(payload, write=True)

        if name in ("read", "glob", "grep", "search", "view", "list"):
            return self._check_path(payload, write=False)

        # Network reads and everything Atrium itself provides (share_artifact,
        # post_chat_message, ...) carry no filesystem risk.
        return GuardDecision.yes()

    def _check_path(self, payload: dict, *, write: bool) -> GuardDecision:
        raw = ""
        for key in _PATH_KEYS:
            if value := payload.get(key):
                raw = str(value)
                break
        if not raw:
            return GuardDecision.yes()

        if _SECRET_PATH.search(raw):
            return self._deny(f"{raw} looks like credential material")

        if write and not self._inside(raw):
            return self._deny(
                f"{raw} is outside the task workspace — write to a relative path instead"
            )
        return GuardDecision.yes()

    def _check_shell(self, command: str) -> GuardDecision:
        if not command.strip():
            return GuardDecision.yes()

        if _SECRET_PATH.search(command):
            return self._deny("command touches credential material")

        if not self.allow_risky:
            for pattern, label in _DANGEROUS:
                if pattern.search(command):
                    return self._deny(f"risky command ({label})")

        for target in _REDIRECT.findall(command):
            if target.startswith(_ALWAYS_WRITABLE):
                continue
            if not self._inside(target):
                return self._deny(f"redirects output to {target}, outside the workspace")

        for target in _CD_ABSOLUTE.findall(command):
            if not self._inside(target):
                return self._deny(f"changes directory to {target}, outside the workspace")

        return GuardDecision.yes()


def build_guard(workspace: Path, settings) -> Guard:
    """Construct the guard for one task from settings."""
    return Guard(
        workspace=Path(workspace),
        enforce=bool(getattr(settings, "enforce_guard", True)),
        allow_risky=bool(getattr(settings, "allow_risky", False)),
        connector_mode=str(getattr(settings, "connector_mode", "dry-run")),
    )
