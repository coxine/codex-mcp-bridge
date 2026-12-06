"""Approval policy guard for Codex app-server bidirectional requests."""

from collections.abc import Iterable
import os
import re
from typing import Any

from .models import DeniedApprovalRecord

_DANGEROUS_COMMAND_PATTERNS = (
    re.compile(r"(^|\s)rm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(/|~|\$HOME)(\s|$)"),
    re.compile(r"(^|\s)(mkfs|fdisk|parted|shutdown|reboot|poweroff)\b"),
    re.compile(r"\bdd\s+if=.*of=/dev/"),
    re.compile(r"\b(curl|wget)\b.*\|\s*(sh|bash|zsh|python|python3)\b"),
    re.compile(r":\(\)\s*\{\s*:\|:&\s*\};:"),
    re.compile(r"\bgit\s+push\b.*(--force|-f)\b"),
    re.compile(r"(^|\s)sudo\b"),
)


def _is_within_root(target: str | None, root: str | None) -> bool:
    """Return True if target path resolves inside root directory."""
    if not target or not root:
        return False
    try:
        real_target = os.path.realpath(os.path.abspath(target))
        real_root = os.path.realpath(os.path.abspath(root))
        return os.path.commonpath([real_target, real_root]) == real_root
    except (ValueError, OSError):
        return False


def _matches_dangerous_pattern(command: str) -> str | None:
    """Return matched pattern description if command looks destructive."""
    for pattern in _DANGEROUS_COMMAND_PATTERNS:
        if pattern.search(command):
            return f"Blocked dangerous command pattern: {pattern.pattern}"
    return None


class ApprovalGuard:
    """Evaluates server-initiated approval and user-input requests from Codex."""

    def __init__(self, mode: str = "workspace_auto") -> None:
        if mode not in ("workspace_auto", "auto_all", "strict"):
            raise ValueError(f"Unsupported approval_mode: {mode}")
        self.mode = mode

    def handle_server_request(
        self,
        method: str,
        params: dict[str, Any],
        workspace_root: str | None,
    ) -> tuple[dict[str, Any], DeniedApprovalRecord | None, dict[str, Any] | None]:
        """Return (rpc_result, optional_denied_record, optional_user_input_request)."""
        match method:
            case "item/commandExecution/requestApproval":
                return self._handle_command_v2(method, params, workspace_root)
            case "execCommandApproval":
                return self._handle_command_v1(method, params, workspace_root)
            case "item/fileChange/requestApproval":
                return self._handle_file_v2(method, params, workspace_root)
            case "applyPatchApproval":
                return self._handle_file_v1(method, params, workspace_root)
            case "item/permissions/requestApproval":
                denied = DeniedApprovalRecord(
                    method=method,
                    summary=f"permissions={params.get('permissions')}",
                    reason="Bridge declines extra permission escalations automatically; confirm with user if needed.",
                )
                return {"permissions": {}}, denied, None
            case "item/tool/requestUserInput":
                req_info = {
                    "questions": params.get("questions") or [],
                    "itemId": params.get("itemId"),
                }
                return {"answers": {}}, None, req_info
            case "mcpServer/elicitation/request":
                denied = DeniedApprovalRecord(
                    method=method,
                    summary=str(params.get("message") or "MCP elicitation request"),
                    reason="Bridge declines interactive MCP elicitation requests.",
                )
                return {"action": "decline"}, denied, None
            case _:
                denied = DeniedApprovalRecord(
                    method=method,
                    summary=f"Unhandled server request: {method}",
                    reason="Unsupported interactive server request declined by bridge.",
                )
                return {"decision": "decline"}, denied, None

    def _evaluate_command(
        self,
        command: str,
        cwd: str | None,
        workspace_root: str | None,
        network_context: Any,
    ) -> tuple[bool, str]:
        if self.mode == "strict":
            return False, "Strict mode declines all command approval escalations."
        if danger := _matches_dangerous_pattern(command):
            return False, danger
        if self.mode == "auto_all":
            return True, "Accepted under auto_all mode."
        if network_context is not None:
            return False, "Network escalation requires user confirmation under workspace_auto mode."
        if workspace_root and cwd and not _is_within_root(cwd, workspace_root):
            return False, f"Command cwd ({cwd}) is outside workspace ({workspace_root})."
        return True, "Accepted within workspace_auto policy."

    def _handle_command_v2(
        self, method: str, params: dict[str, Any], workspace_root: str | None
    ) -> tuple[dict[str, Any], DeniedApprovalRecord | None, None]:
        command = str(params.get("command") or "")
        allowed, reason = self._evaluate_command(
            command=command,
            cwd=params.get("cwd"),
            workspace_root=workspace_root,
            network_context=params.get("networkApprovalContext"),
        )
        if allowed:
            return {"decision": "accept"}, None, None
        return {"decision": "decline"}, DeniedApprovalRecord(method, command or "<empty>", reason), None

    def _handle_command_v1(
        self, method: str, params: dict[str, Any], workspace_root: str | None
    ) -> tuple[dict[str, Any], DeniedApprovalRecord | None, None]:
        raw_cmd = params.get("command") or []
        command = " ".join(str(x) for x in raw_cmd) if isinstance(raw_cmd, list) else str(raw_cmd)
        allowed, reason = self._evaluate_command(
            command=command,
            cwd=params.get("cwd"),
            workspace_root=workspace_root,
            network_context=None,
        )
        if allowed:
            return {"decision": "approved"}, None, None
        return {"decision": "denied"}, DeniedApprovalRecord(method, command or "<empty>", reason), None

    def _handle_file_v2(
        self, method: str, params: dict[str, Any], workspace_root: str | None
    ) -> tuple[dict[str, Any], DeniedApprovalRecord | None, None]:
        grant_root = params.get("grantRoot")
        if self.mode == "strict":
            return (
                {"decision": "decline"},
                DeniedApprovalRecord(method, f"grantRoot={grant_root}", "Strict mode declines file change escalations."),
                None,
            )
        if self.mode == "workspace_auto" and grant_root and workspace_root and not _is_within_root(grant_root, workspace_root):
            return (
                {"decision": "decline"},
                DeniedApprovalRecord(
                    method,
                    f"grantRoot={grant_root}",
                    f"Requested file write root ({grant_root}) is outside workspace ({workspace_root}).",
                ),
                None,
            )
        return {"decision": "accept"}, None, None

    def _handle_file_v1(
        self, method: str, params: dict[str, Any], workspace_root: str | None
    ) -> tuple[dict[str, Any], DeniedApprovalRecord | None, None]:
        file_changes = params.get("fileChanges") or {}
        paths: Iterable[str] = file_changes.keys() if isinstance(file_changes, dict) else ()
        if self.mode == "strict":
            return (
                {"decision": "denied"},
                DeniedApprovalRecord(method, ", ".join(paths) or "<patch>", "Strict mode declines patch escalations."),
                None,
            )
        if self.mode == "workspace_auto" and workspace_root:
            if outside := [p for p in paths if not _is_within_root(p, workspace_root)]:
                return (
                    {"decision": "denied"},
                    DeniedApprovalRecord(
                        method,
                        ", ".join(outside),
                        f"Patch targets files outside workspace ({workspace_root}).",
                    ),
                    None,
                )
        return {"decision": "approved"}, None, None
