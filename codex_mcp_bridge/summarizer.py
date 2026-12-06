"""Anti-noise formatter that turns Codex turn state into concise orchestrator reports."""

import json
from typing import Any

from .models import TurnState


def tail_lines(text: str, max_lines: int) -> str:
    """Return the last max_lines lines of text."""
    if not text:
        return ""
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text.strip()
    return "\n".join(lines[-max_lines:]).strip()


def build_turn_payload(
    state: TurnState,
    include_diff: bool = False,
    max_diff_chars: int = 4000,
) -> dict[str, Any]:
    """Build a compact structured dictionary from a TurnState."""
    seen_files: set[tuple[str, str]] = set()
    dedup_files: list[dict[str, str]] = []
    for fc in state.file_changes:
        key = (fc.path, fc.kind)
        if key not in seen_files:
            seen_files.add(key)
            dedup_files.append({"path": fc.path, "kind": fc.kind})

    commands_payload: list[dict[str, Any]] = []
    for cmd in state.commands:
        entry: dict[str, Any] = {
            "command": cmd.command,
            "status": cmd.status,
            "exit_code": cmd.exit_code,
        }
        if cmd.duration_ms is not None:
            entry["duration_ms"] = cmd.duration_ms
        if cmd.output_tail and (cmd.exit_code not in (None, 0) or cmd.status == "failed"):
            entry["error_output_tail"] = cmd.output_tail
        commands_payload.append(entry)

    payload: dict[str, Any] = {
        "thread_id": state.thread_id,
        "turn_id": state.turn_id,
        "status": state.status,
        "duration_ms": state.duration_ms,
        "final_message": state.agent_messages[-1] if state.agent_messages else None,
        "changed_files": dedup_files,
        "commands_run": commands_payload,
    }

    if state.plan_text:
        payload["plan"] = state.plan_text
    if state.denied_approvals:
        payload["denied_approvals"] = [
            {"method": d.method, "summary": d.summary, "reason": d.reason}
            for d in state.denied_approvals
        ]
    if state.user_input_requests:
        payload["pending_user_input"] = state.user_input_requests
    if state.errors:
        payload["errors"] = state.errors
    if state.token_usage:
        payload["token_usage"] = state.token_usage
    if include_diff and state.latest_diff:
        diff = state.latest_diff
        if len(diff) > max_diff_chars:
            diff = diff[:max_diff_chars] + f"\n... [truncated {len(state.latest_diff) - max_diff_chars} chars]"
        payload["diff_preview"] = diff

    return payload


def format_turn_summary(
    state: TurnState,
    include_diff: bool = False,
    max_diff_chars: int = 4000,
) -> str:
    """Format a TurnState as compact JSON for reliable orchestrator consumption."""
    return json.dumps(
        build_turn_payload(state, include_diff=include_diff, max_diff_chars=max_diff_chars),
        ensure_ascii=False,
        indent=2,
    )
