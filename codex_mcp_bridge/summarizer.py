"""Anti-noise formatter that turns Codex turn state into concise orchestrator reports."""

from ast import literal_eval
import json
import re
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


def _command_preview(command: str, max_chars: int = 160) -> str:
    lines = command.splitlines()
    if not lines:
        return command
    first_line = lines[0]
    suffix = f" [+{len(lines) - 1} lines]" if len(lines) > 1 else ""
    available = max_chars - len(suffix)
    if len(first_line) > available:
        first_line = first_line[:available - 3].rstrip() + "..."
    return first_line + suffix


_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
_SAME_GIT_PATH = re.compile(r"^a/(.+) b/\1$")
_GIT_PATHS = re.compile(r'^(?:"(?:[^"\\]|\\.)*"|a/.*?) ("(?:[^"\\]|\\.)*"|b/.*)$')


def _diff_path(header_path: str) -> str:
    path = header_path.partition("\t")[0]
    if path.startswith('"') and path.endswith('"'):
        # Git C-quotes special characters and encodes non-ASCII bytes with octal escapes.
        try:
            path = literal_eval("b" + path).decode("utf-8", errors="replace")
        except (SyntaxError, ValueError):
            pass
    if path.startswith(("a/", "b/")):
        return path[2:]
    return path


def _build_diff_stat(diff: str, changed_files: list[dict[str, str]]) -> dict[str, Any]:
    files: dict[str, dict[str, Any]] = {}
    git_path = old_path = None
    current_file = None
    old_remaining = new_remaining = 0

    for line in diff.split("\n"):
        line = line.removesuffix("\r")
        if line.startswith("diff --git "):
            if git_path and current_file is None:
                files.setdefault(git_path, {"path": git_path, "insertions": 0, "deletions": 0})
            header = line[len("diff --git "):]
            if same_path := _SAME_GIT_PATH.fullmatch(header):
                git_path = same_path[1]
            else:
                paths = _GIT_PATHS.fullmatch(header)
                git_path = _diff_path(paths[1]) if paths else None
            old_path = current_file = None
            old_remaining = new_remaining = 0
        elif current_file is not None and (hunk := _HUNK_HEADER.match(line)):
            old_remaining = int(hunk[1] or 1)
            new_remaining = int(hunk[2] or 1)
        elif current_file is not None and (old_remaining or new_remaining):
            # A hunk's content can itself start with "--- " or "+++ ".
            if line.startswith("+"):
                current_file["insertions"] += 1
                new_remaining -= 1
            elif line.startswith("-"):
                current_file["deletions"] += 1
                old_remaining -= 1
            elif line.startswith(" "):
                old_remaining -= 1
                new_remaining -= 1
        elif line.startswith("--- "):
            old_path = _diff_path(line[4:])
        elif line.startswith("+++ ") and old_path is not None:
            new_path = _diff_path(line[4:])
            path = old_path if new_path == "/dev/null" else new_path
            current_file = files.setdefault(path, {"path": path, "insertions": 0, "deletions": 0})
            old_path = None

    if git_path and current_file is None:
        files.setdefault(git_path, {"path": git_path, "insertions": 0, "deletions": 0})
    if not files:
        for change in changed_files:
            path = change["path"]
            files.setdefault(path, {"path": path, "insertions": 0, "deletions": 0})
    return {
        "files_changed": len(files),
        "insertions": sum(file["insertions"] for file in files.values()),
        "deletions": sum(file["deletions"] for file in files.values()),
        "files": list(files.values()),
    }


def build_turn_payload(
    state: TurnState,
    include_diff: bool = False,
    max_diff_chars: int = 4000,
    include_command_bodies: bool = False,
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
            "command": cmd.command if include_command_bodies else _command_preview(cmd.command),
            "status": cmd.status,
            "exit_code": cmd.exit_code,
        }
        if cmd.duration_ms is not None:
            entry["duration_ms"] = cmd.duration_ms
        if cmd.output_tail:
            if cmd.exit_code not in (None, 0) or cmd.status == "failed":
                entry["error_output_tail"] = (
                    cmd.output_tail if include_command_bodies else tail_lines(cmd.output_tail, 10)
                )
            elif include_command_bodies:
                entry["output_tail"] = cmd.output_tail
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
    diff = state.latest_diff or ""
    if diff or dedup_files:
        payload["diff_stat"] = _build_diff_stat(diff, dedup_files)
    if include_diff and diff:
        if len(diff) > max_diff_chars:
            diff = diff[:max_diff_chars] + f"\n... [truncated {len(diff) - max_diff_chars} chars]"
        payload["diff_preview"] = diff

    return payload


def format_turn_summary(
    state: TurnState,
    include_diff: bool = False,
    max_diff_chars: int = 4000,
    include_command_bodies: bool = False,
) -> str:
    """Format a TurnState as compact JSON for reliable orchestrator consumption."""
    return json.dumps(
        build_turn_payload(
            state,
            include_diff=include_diff,
            max_diff_chars=max_diff_chars,
            include_command_bodies=include_command_bodies,
        ),
        ensure_ascii=False,
        indent=2,
    )
