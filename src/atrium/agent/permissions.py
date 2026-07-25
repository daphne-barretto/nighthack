"""Risk classification for agent tool calls.

Atrium agents run without anyone watching, so ``on_permission_request`` is the last line
of defence. The policy is deliberately asymmetric: anything confined to the task's own
sandbox workspace runs unattended, while anything that reaches outside it — the wider
filesystem, the network as a mutation, credentials, or the shell escapes below — gets
escalated to a human in Zoom.

Everything unrecognised escalates. A new SDK permission variant we have never seen must
never silently auto-approve.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class Risk(StrEnum):
    LOW = "low"
    HIGH = "high"


@dataclass(slots=True)
class Assessment:
    risk: Risk
    summary: str
    detail: str = ""
    reason: str = ""

    @property
    def needs_human(self) -> bool:
        return self.risk is Risk.HIGH


# Shell constructs that are dangerous regardless of where they run.
_DANGEROUS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\brm\s+(-[a-zA-Z]*[rf][a-zA-Z]*\s+)+"), "recursive/forced delete"),
    (re.compile(r"\bsudo\b"), "privilege escalation"),
    (re.compile(r"\bdoas\b"), "privilege escalation"),
    (re.compile(r"\b(mkfs|fdisk|diskutil)\b"), "disk operation"),
    (re.compile(r"\bdd\b.*\bof="), "raw disk write"),
    (re.compile(r"\bchmod\s+(-[a-zA-Z]+\s+)*777\b"), "world-writable permissions"),
    (re.compile(r"\b(curl|wget)\b[^|]*\|\s*(ba|z|k|)sh"), "pipe-to-shell"),
    (re.compile(r"\bgit\s+push\b"), "pushing to a remote"),
    (re.compile(r"\bgit\s+.*\b(reset\s+--hard|clean\s+-[a-zA-Z]*f)"), "destructive git"),
    (re.compile(r"\b(ssh|scp|rsync)\b"), "remote host access"),
    (re.compile(r"\b(npm|pnpm|yarn)\s+publish\b"), "package publish"),
    (re.compile(r"\btwine\s+upload\b"), "package publish"),
    (re.compile(r"\b(shutdown|reboot|halt)\b"), "host power control"),
    (re.compile(r"\bkillall\b|\bpkill\b"), "broad process kill"),
    (re.compile(r"\b(gh|aws|gcloud|az)\s+"), "cloud/GitHub CLI mutation"),
    (re.compile(r">\s*/(?!tmp|dev/null)"), "redirect outside workspace"),
    (re.compile(r"\b(cat|less|head|tail)\b[^|;&]*"
                r"(\.env|id_rsa|id_ed25519|credentials|\.aws/|\.ssh/|\.netrc)"),
     "reading credentials"),
)

# Credential-ish paths the agent has no business touching even read-only.
_SENSITIVE_PATH = re.compile(
    r"(^|/)(\.env(\..*)?|\.git-credentials|\.netrc|id_rsa|id_ed25519|"
    r"\.ssh/|\.aws/|\.config/gh/|\.copilot/|\.gnupg/)"
)


def _within(path_str: str, root: Path | None) -> bool:
    if root is None:
        return False
    try:
        candidate = Path(path_str).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        candidate.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return False
    return True


_REDIRECT_TARGET = re.compile(r">{1,2}\s*(/[^\s;|&)]+)")


def _scan_shell(text: str, workspace: Path | None = None) -> str | None:
    lowered = text.lower()
    for pattern, label in _DANGEROUS_PATTERNS:
        if not pattern.search(lowered):
            continue
        if label == "redirect outside workspace" and workspace is not None:
            # An absolute-path redirect that stays inside the task's own sandbox
            # workspace is exactly what the agent is supposed to do.
            targets = _REDIRECT_TARGET.findall(text)
            if targets and all(_within(t, workspace) for t in targets):
                continue
        return label
    return None


def classify(request: object, workspace: Path | None = None) -> Assessment:
    """Decide whether a pending tool call can proceed without a human."""
    kind = getattr(request, "kind", None) or type(request).__name__.replace(
        "PermissionRequest", ""
    ).lower()

    # Our own custom tools (share_artifact, post_update, ...) are Atrium code, not agent code.
    if hasattr(request, "tool_name") and not hasattr(request, "commands"):
        name = getattr(request, "tool_name", "tool")
        return Assessment(Risk.LOW, f"custom tool `{name}`", reason="atrium-owned tool")

    if hasattr(request, "url"):
        url = str(getattr(request, "url", ""))
        return Assessment(Risk.LOW, f"fetch {url}", detail=url, reason="network read")

    if hasattr(request, "path") and not hasattr(request, "commands"):
        path = str(getattr(request, "path", ""))
        if _SENSITIVE_PATH.search(path):
            return Assessment(
                Risk.HIGH, "read a sensitive file", detail=path, reason="credential path"
            )
        return Assessment(Risk.LOW, f"read {Path(path).name}", detail=path, reason="read")

    if hasattr(request, "file_name"):
        file_name = str(getattr(request, "file_name", ""))
        if _SENSITIVE_PATH.search(file_name):
            return Assessment(
                Risk.HIGH, "write a sensitive file", detail=file_name, reason="credential path"
            )
        if workspace is not None and not _within(file_name, workspace):
            return Assessment(
                Risk.HIGH,
                f"write outside the workspace: {file_name}",
                detail=file_name,
                reason="escapes sandbox",
            )
        return Assessment(
            Risk.LOW, f"write {Path(file_name).name}", detail=file_name, reason="sandboxed write"
        )

    if hasattr(request, "commands") or hasattr(request, "full_command_text"):
        command = str(getattr(request, "full_command_text", "") or "")
        if getattr(request, "request_sandbox_bypass", False):
            return Assessment(
                Risk.HIGH, "run a command outside the sandbox", detail=command,
                reason="sandbox bypass requested",
            )
        danger = _scan_shell(command, workspace)
        if danger is not None:
            return Assessment(
                Risk.HIGH, f"run a risky command ({danger})", detail=command, reason=danger
            )
        for path in getattr(request, "possible_paths", None) or []:
            text = str(path)
            if _SENSITIVE_PATH.search(text):
                return Assessment(
                    Risk.HIGH, "touch a sensitive path", detail=command, reason="credential path"
                )
            if getattr(request, "has_write_file_redirection", False) and not _within(
                text, workspace
            ):
                return Assessment(
                    Risk.HIGH,
                    "write outside the workspace",
                    detail=command,
                    reason="escapes sandbox",
                )
        return Assessment(
            Risk.LOW, f"run `{_short(command)}`", detail=command, reason="sandboxed shell"
        )

    # Memory writes, MCP servers, hooks, extension management and anything new.
    return Assessment(
        Risk.HIGH,
        f"perform a {kind} operation",
        detail=str(getattr(request, "intention", "") or ""),
        reason="unrecognised permission kind",
    )


def _short(command: str, limit: int = 80) -> str:
    collapsed = " ".join(command.split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 1] + "…"


def describe(request: object) -> str:
    """Human-readable one-liner used in Zoom approval cards and the activity feed."""
    if text := getattr(request, "full_command_text", None):
        return _short(str(text))
    for attr in ("file_name", "path", "url", "tool_name"):
        if value := getattr(request, attr, None):
            return str(value)
    return type(request).__name__


def safe_split(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()
