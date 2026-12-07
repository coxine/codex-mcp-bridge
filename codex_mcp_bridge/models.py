"""Data models and configuration for the Codex MCP bridge."""

from dataclasses import dataclass, field
import os
import shutil
import threading
from typing import Any


def normalize_optional_string(value: str | None) -> str | None:
    """Strip an optional configuration value and treat blank strings as unset."""
    return (value or "").strip() or None


def resolve_default_codex_bin() -> str:
    """Resolve the Codex CLI binary from CODEX_BIN, PATH, or ~/.local/bin/codex."""
    if env_bin := os.environ.get("CODEX_BIN"):
        return env_bin
    if found := shutil.which("codex"):
        return found
    local_bin = os.path.expanduser("~/.local/bin/codex")
    if os.path.exists(local_bin):
        return local_bin
    return "codex"


@dataclass(slots=True)
class BridgeConfig:
    """Runtime configuration for the Codex app-server MCP bridge."""

    codex_bin: str = field(default_factory=resolve_default_codex_bin)
    approval_mode: str = "workspace_auto"  # workspace_auto | auto_all | strict
    default_sandbox: str = "workspace-write"  # read-only | workspace-write | danger-full-access
    default_approval_policy: str = "on-request"  # untrusted | on-request | never
    default_wait_seconds: float = 120.0
    rpc_timeout_seconds: float = 30.0
    default_model: str | None = None
    max_diff_chars: int = 4000
    max_failed_output_lines: int = 25
    default_effort: str | None = None


@dataclass(slots=True)
class CommandRecord:
    """Summary of a command executed by Codex during a turn."""

    item_id: str
    command: str
    cwd: str | None = None
    exit_code: int | None = None
    duration_ms: int | None = None
    status: str = "completed"
    output_tail: str | None = None


@dataclass(slots=True)
class FileChangeRecord:
    """Summary of a file modified by Codex during a turn."""

    path: str
    kind: str = "update"


@dataclass(slots=True)
class DeniedApprovalRecord:
    """Record of an approval or user-input request blocked by the bridge."""

    method: str
    summary: str
    reason: str


@dataclass(slots=True)
class TurnState:
    """Tracked state for a single Codex turn, filtering noisy delta streams."""

    thread_id: str
    turn_id: str
    status: str = "inProgress"
    started_at: float = 0.0
    completed_at: float | None = None
    duration_ms: int | None = None
    agent_messages: list[str] = field(default_factory=list)
    plan_text: str | None = None
    commands: list[CommandRecord] = field(default_factory=list)
    file_changes: list[FileChangeRecord] = field(default_factory=list)
    latest_diff: str | None = None
    denied_approvals: list[DeniedApprovalRecord] = field(default_factory=list)
    user_input_requests: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    token_usage: dict[str, Any] | None = None
    done_event: threading.Event = field(default_factory=threading.Event)
