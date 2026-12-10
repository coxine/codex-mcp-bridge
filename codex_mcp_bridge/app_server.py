"""Bidirectional JSON-RPC 2.0 client for `codex app-server --listen stdio://`."""

from collections import deque
from collections.abc import Callable, Sequence
import json
import logging
import subprocess
import threading
import time
from typing import Any

from .approval_guard import ApprovalGuard
from .models import (
    BridgeConfig,
    CommandRecord,
    FileChangeRecord,
    TurnState,
    normalize_optional_string,
)
from .summarizer import tail_lines

logger = logging.getLogger(__name__)

_SANDBOX_POLICY_TYPES = {
    "read-only": "readOnly",
    "workspace-write": "workspaceWrite",
    "danger-full-access": "dangerFullAccess",
}


class AppServerError(RuntimeError):
    """Raised when the Codex app-server returns a JSON-RPC error or exits unexpectedly."""


class _PendingCall:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: dict[str, Any] | None = None


def _normalize_patch_kind(kind: Any) -> str:
    if isinstance(kind, str):
        return kind
    if isinstance(kind, dict):
        if "type" in kind:
            return str(kind["type"])
        if kind:
            return str(next(iter(kind.keys())))
    return "update"


def _make_text_input(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": text}]


class CodexAppServerClient:
    """Manages a local `codex app-server` subprocess and correlates threads/turns."""

    def __init__(
        self,
        config: BridgeConfig,
        process_factory: Callable[[list[str]], subprocess.Popen[str]] | None = None,
    ) -> None:
        self.config = config
        self.guard = ApprovalGuard(mode=config.approval_mode)
        self._process_factory = process_factory

        self._lifecycle_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._rpc_lock = threading.Lock()
        self._state_lock = threading.Lock()

        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=40)

        self._next_id = 1
        self._pending: dict[int, _PendingCall] = {}

        self._loaded_threads: set[str] = set()
        self._thread_cwds: dict[str, str] = {}
        self._turns: dict[tuple[str, str], TurnState] = {}
        self._latest_turn_by_thread: dict[str, str] = {}

    def ensure_started(self) -> None:
        """Start `codex app-server` and complete the initialize handshake if needed."""
        with self._lifecycle_lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            self._start_locked()

    def _start_locked(self) -> None:
        self._cleanup_process_locked()
        self._stderr_tail.clear()
        with self._state_lock:
            self._loaded_threads.clear()
            self._thread_cwds.clear()
            self._turns.clear()
            self._latest_turn_by_thread.clear()

        cmd = [self.config.codex_bin, "app-server", "--listen", "stdio://"]
        logger.info("Starting Codex app-server: %s", " ".join(cmd))
        if self._process_factory is not None:
            proc = self._process_factory(cmd)
        else:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )

        self._proc = proc
        self._reader_thread = threading.Thread(
            target=self._read_stdout_loop,
            args=(proc,),
            name="codex-app-server-stdout",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr_loop,
            args=(proc,),
            name="codex-app-server-stderr",
            daemon=True,
        )
        self._reader_thread.start()
        self._stderr_thread.start()

        self._rpc_call(
            "initialize",
            {
                "clientInfo": {
                    "name": "codex-mcp-bridge",
                    "title": "Codex MCP Bridge",
                    "version": "0.2.0",
                },
                "capabilities": {"experimentalApi": True},
            },
        )
        self._send_notification("initialized", None)

    def close(self) -> None:
        """Terminate the managed app-server subprocess."""
        with self._lifecycle_lock:
            self._cleanup_process_locked()

    def _cleanup_process_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        # Finish handling the old process's notifications before restarting.
        for reader in (self._reader_thread, self._stderr_thread):
            if reader is not None:
                reader.join()
        self._reader_thread = None
        self._stderr_thread = None
        for stream in (proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass

    def _write_json_line(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False)
        with self._write_lock:
            proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                raise AppServerError("Codex app-server is not running.")
            try:
                proc.stdin.write(line + "\n")
                proc.stdin.flush()
            except OSError as exc:
                raise AppServerError(f"Failed writing to Codex app-server stdin: {exc}") from exc

    def _send_notification(self, method: str, params: dict[str, Any] | None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._write_json_line(msg)

    def _rpc_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        timeout = timeout if timeout is not None else self.config.rpc_timeout_seconds
        pending = _PendingCall()
        with self._rpc_lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = pending

        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params

        try:
            self._write_json_line(msg)
        except Exception:
            with self._rpc_lock:
                self._pending.pop(req_id, None)
            raise

        if not pending.event.wait(timeout=timeout):
            with self._rpc_lock:
                self._pending.pop(req_id, None)
            raise AppServerError(f"RPC call '{method}' timed out after {timeout}s.")

        if pending.error is not None:
            code = pending.error.get("code")
            err_msg = pending.error.get("message", "Unknown JSON-RPC error")
            raise AppServerError(f"RPC '{method}' failed ({code}): {err_msg}")
        return pending.result

    def _read_stderr_loop(self, proc: subprocess.Popen[str]) -> None:
        if proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                if stripped := line.rstrip("\r\n"):
                    self._stderr_tail.append(stripped)
                    logger.debug("app-server stderr: %s", stripped)
        except Exception:
            pass

    def _read_stdout_loop(self, proc: subprocess.Popen[str]) -> None:
        if proc.stdout is None:
            return
        try:
            for raw_line in proc.stdout:
                if not (line := raw_line.strip()):
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning("Ignoring non-JSON line from app-server: %s", line[:200])
                    continue
                self._dispatch_incoming(msg)
        finally:
            self._on_process_exit(proc)

    def _on_process_exit(self, proc: subprocess.Popen[str]) -> None:
        rc = proc.poll()
        stderr_summary = "\n".join(self._stderr_tail)
        reason = f"Codex app-server exited (code={rc})."
        if stderr_summary:
            reason = f"{reason}\nRecent stderr:\n{stderr_summary}"

        with self._rpc_lock:
            pending_items = list(self._pending.items())
            self._pending.clear()
        for _, pending in pending_items:
            pending.error = {"code": -32000, "message": reason}
            pending.event.set()

        with self._state_lock:
            for state in self._turns.values():
                if state.status == "inProgress":
                    state.status = "failed"
                    state.errors.append(reason)
                    state.done_event.set()

    def _dispatch_incoming(self, msg: dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        has_method = "method" in msg and msg["method"] is not None

        if has_id and not has_method:
            req_id = msg["id"]
            with self._rpc_lock:
                pending = self._pending.pop(req_id, None)
            if pending is not None:
                if msg.get("error") is not None:
                    pending.error = msg["error"]
                else:
                    pending.result = msg.get("result")
                pending.event.set()
            return

        if has_id and has_method:
            self._handle_server_request(msg["id"], str(msg["method"]), msg.get("params") or {})
            return

        if has_method:
            self._handle_notification(str(msg["method"]), msg.get("params") or {})

    def _handle_server_request(self, req_id: Any, method: str, params: dict[str, Any]) -> None:
        thread_id = params.get("threadId") or params.get("conversationId")
        turn_id = params.get("turnId")
        with self._state_lock:
            workspace_root = self._thread_cwds.get(thread_id) if thread_id else None

        try:
            result, denied, user_input_req = self.guard.handle_server_request(
                method=method,
                params=params,
                workspace_root=workspace_root,
            )
            self._write_json_line({"jsonrpc": "2.0", "id": req_id, "result": result})
        except Exception as exc:
            logger.exception("Error handling server request %s", method)
            self._write_json_line(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": str(exc)},
                }
            )
            return

        if (denied is not None or user_input_req is not None) and thread_id:
            if state := self._resolve_turn_for_event(thread_id, turn_id):
                with self._state_lock:
                    if denied is not None:
                        state.denied_approvals.append(denied)
                    if user_input_req is not None:
                        state.user_input_requests.append(user_input_req)

    def _get_or_create_turn(self, thread_id: str, turn_id: str) -> TurnState:
        key = (thread_id, turn_id)
        with self._state_lock:
            state = self._turns.get(key)
            if state is None:
                state = TurnState(thread_id=thread_id, turn_id=turn_id, started_at=time.time())
                self._turns[key] = state
            self._latest_turn_by_thread[thread_id] = turn_id
            return state

    def _resolve_turn_for_event(self, thread_id: str | None, turn_id: str | None) -> TurnState | None:
        if not thread_id:
            return None
        if turn_id:
            return self._get_or_create_turn(thread_id, turn_id)
        with self._state_lock:
            if latest_id := self._latest_turn_by_thread.get(thread_id):
                return self._turns.get((thread_id, latest_id))
        return None

    def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        match method:
            case "turn/started":
                thread_id = str(params.get("threadId") or "")
                turn_id = str((params.get("turn") or {}).get("id") or "")
                if thread_id and turn_id:
                    self._get_or_create_turn(thread_id, turn_id)
            case "item/completed":
                thread_id = str(params.get("threadId") or "")
                turn_id = str(params.get("turnId") or "")
                if thread_id and turn_id:
                    state = self._get_or_create_turn(thread_id, turn_id)
                    self._record_completed_item(state, params.get("item") or {})
            case "turn/diff/updated":
                thread_id = str(params.get("threadId") or "")
                turn_id = str(params.get("turnId") or "")
                if thread_id and turn_id:
                    state = self._get_or_create_turn(thread_id, turn_id)
                    with self._state_lock:
                        state.latest_diff = params.get("diff")
            case "turn/plan/updated":
                thread_id = str(params.get("threadId") or "")
                turn_id = str(params.get("turnId") or "")
                plan = params.get("plan")
                if thread_id and turn_id and isinstance(plan, list):
                    state = self._get_or_create_turn(thread_id, turn_id)
                    lines = [
                        f"- [{step.get('status', 'pending')}] {step.get('step', '')}"
                        for step in plan
                        if isinstance(step, dict)
                    ]
                    with self._state_lock:
                        state.plan_text = "\n".join(lines)
            case "thread/tokenUsage/updated":
                thread_id = str(params.get("threadId") or "")
                turn_id = str(params.get("turnId") or "")
                if thread_id and turn_id:
                    state = self._get_or_create_turn(thread_id, turn_id)
                    with self._state_lock:
                        state.token_usage = params.get("tokenUsage")
            case "error":
                if not params.get("willRetry", False) and (err := params.get("error")):
                    if state := self._resolve_turn_for_event(params.get("threadId"), params.get("turnId")):
                        msg = str(err.get("message") or "Unknown turn error")
                        with self._state_lock:
                            state.errors.append(msg)
            case "turn/completed":
                thread_id = str(params.get("threadId") or "")
                turn = params.get("turn") or {}
                turn_id = str(turn.get("id") or "")
                if not thread_id or not turn_id:
                    return
                state = self._get_or_create_turn(thread_id, turn_id)
                with self._state_lock:
                    state.status = str(turn.get("status") or "completed")
                    state.completed_at = time.time()
                    state.duration_ms = turn.get("durationMs")
                    err = turn.get("error")
                    if isinstance(err, dict) and err.get("message"):
                        err_msg = str(err["message"])
                        if err_msg not in state.errors:
                            state.errors.append(err_msg)
                    state.done_event.set()

    def _record_completed_item(self, state: TurnState, item: dict[str, Any]) -> None:
        item_type = item.get("type")
        with self._state_lock:
            match item_type:
                case "agentMessage":
                    if text := item.get("text"):
                        state.agent_messages.append(str(text))
                case "plan":
                    if text := item.get("text"):
                        state.plan_text = str(text)
                case "commandExecution":
                    aggregated = str(item.get("aggregatedOutput") or "")
                    state.commands.append(
                        CommandRecord(
                            item_id=str(item.get("id") or ""),
                            command=str(item.get("command") or ""),
                            cwd=item.get("cwd"),
                            exit_code=item.get("exitCode"),
                            duration_ms=item.get("durationMs"),
                            status=str(item.get("status") or "completed"),
                            output_tail=tail_lines(aggregated, self.config.max_failed_output_lines),
                        )
                    )
                case "fileChange":
                    for ch in item.get("changes") or []:
                        if isinstance(ch, dict) and ch.get("path"):
                            state.file_changes.append(
                                FileChangeRecord(
                                    path=str(ch["path"]),
                                    kind=_normalize_patch_kind(ch.get("kind")),
                                )
                            )

    def start_thread_and_turn(
        self,
        prompt: str,
        cwd: str | None = None,
        model: str | None = None,
        sandbox: str | None = None,
        approval_policy: str | None = None,
        developer_instructions: str | None = None,
        wait_seconds: float | None = None,
        effort: str | None = None,
    ) -> TurnState:
        """Create a new Codex thread and execute its first turn."""
        self.ensure_started()
        thread_params: dict[str, Any] = {
            "sandbox": sandbox or self.config.default_sandbox,
            "approvalPolicy": approval_policy or self.config.default_approval_policy,
        }
        if cwd:
            thread_params["cwd"] = cwd
        chosen_model = normalize_optional_string(model) or normalize_optional_string(
            self.config.default_model
        )
        if chosen_model:
            thread_params["model"] = chosen_model
        if developer_instructions:
            thread_params["developerInstructions"] = developer_instructions

        res = self._rpc_call("thread/start", thread_params)
        thread = res.get("thread") or {}
        thread_id = str(thread["id"])
        effective_cwd = res.get("cwd") or thread.get("cwd") or cwd
        with self._state_lock:
            self._loaded_threads.add(thread_id)
            if effective_cwd:
                self._thread_cwds[thread_id] = str(effective_cwd)

        chosen_effort = normalize_optional_string(effort) or normalize_optional_string(
            self.config.default_effort
        )
        return self._run_turn(
            thread_id, prompt, cwd, chosen_model, wait_seconds,
            effort=chosen_effort,
            sandbox=sandbox,
            approval_policy=approval_policy,
        )

    def continue_thread(
        self,
        thread_id: str,
        prompt: str,
        cwd: str | None = None,
        model: str | None = None,
        sandbox: str | None = None,
        approval_policy: str | None = None,
        wait_seconds: float | None = None,
        effort: str | None = None,
    ) -> TurnState:
        """Continue an existing thread, resuming it first if not loaded in memory."""
        model = normalize_optional_string(model)
        effort = normalize_optional_string(effort)
        self.ensure_started()
        with self._state_lock:
            is_loaded = thread_id in self._loaded_threads

        if not is_loaded:
            resume_params: dict[str, Any] = {"threadId": thread_id}
            if cwd:
                resume_params["cwd"] = cwd
            if model:
                resume_params["model"] = model
            if sandbox:
                resume_params["sandbox"] = sandbox
            if approval_policy:
                resume_params["approvalPolicy"] = approval_policy
            res = self._rpc_call("thread/resume", resume_params)
            thread = res.get("thread") or {}
            effective_cwd = res.get("cwd") or thread.get("cwd") or cwd
            with self._state_lock:
                self._loaded_threads.add(thread_id)
                if effective_cwd:
                    self._thread_cwds[thread_id] = str(effective_cwd)

        return self._run_turn(
            thread_id, prompt, cwd, model, wait_seconds,
            effort=effort,
            sandbox=sandbox,
            approval_policy=approval_policy,
        )

    def fork_thread_and_turn(
        self,
        thread_id: str,
        prompt: str,
        cwd: str | None = None,
        model: str | None = None,
        sandbox: str | None = None,
        approval_policy: str | None = None,
        wait_seconds: float | None = None,
        effort: str | None = None,
    ) -> TurnState:
        """Fork an existing thread into a new branch and start a turn on the fork."""
        model = normalize_optional_string(model)
        effort = normalize_optional_string(effort)
        self.ensure_started()
        fork_params: dict[str, Any] = {"threadId": thread_id}
        if cwd:
            fork_params["cwd"] = cwd
        if model:
            fork_params["model"] = model
        if sandbox:
            fork_params["sandbox"] = sandbox
        if approval_policy:
            fork_params["approvalPolicy"] = approval_policy

        res = self._rpc_call("thread/fork", fork_params)
        forked = res.get("thread") or {}
        forked_id = str(forked["id"])
        effective_cwd = res.get("cwd") or forked.get("cwd") or cwd
        with self._state_lock:
            self._loaded_threads.add(forked_id)
            if effective_cwd:
                self._thread_cwds[forked_id] = str(effective_cwd)

        return self._run_turn(
            forked_id, prompt, cwd, model, wait_seconds,
            effort=effort,
            sandbox=sandbox,
            approval_policy=approval_policy,
        )

    def _run_turn(
        self,
        thread_id: str,
        prompt: str,
        cwd: str | None,
        model: str | None,
        wait_seconds: float | None,
        effort: str | None = None,
        *,
        sandbox: str | None = None,
        approval_policy: str | None = None,
    ) -> TurnState:
        turn_params: dict[str, Any] = {
            "threadId": thread_id,
            "input": _make_text_input(prompt),
        }
        if cwd:
            turn_params["cwd"] = cwd
        if model:
            turn_params["model"] = model
        if effort:
            turn_params["effort"] = effort
        if sandbox:
            turn_params["sandboxPolicy"] = {"type": _SANDBOX_POLICY_TYPES[sandbox]}
        if approval_policy:
            turn_params["approvalPolicy"] = approval_policy

        res = self._rpc_call("turn/start", turn_params)
        turn_id = str((res.get("turn") or {})["id"])
        state = self._get_or_create_turn(thread_id, turn_id)

        effective_wait = (
            self.config.default_wait_seconds if wait_seconds is None else float(wait_seconds)
        )
        if effective_wait > 0:
            state.done_event.wait(timeout=effective_wait)
        return state

    def steer_turn(
        self,
        thread_id: str,
        instruction: str,
        turn_id: str | None = None,
    ) -> dict[str, Any]:
        """Inject mid-turn guidance into an active Codex turn."""
        self.ensure_started()
        target_turn_id = turn_id
        if not target_turn_id:
            with self._state_lock:
                target_turn_id = self._latest_turn_by_thread.get(thread_id)
        if not target_turn_id:
            raise AppServerError(f"No known turn for thread '{thread_id}'.")

        res = self._rpc_call(
            "turn/steer",
            {
                "threadId": thread_id,
                "expectedTurnId": target_turn_id,
                "input": _make_text_input(instruction),
            },
        )
        return {
            "thread_id": thread_id,
            "turn_id": str(res.get("turnId") or target_turn_id),
            "steered": True,
        }

    def interrupt_turn(
        self,
        thread_id: str,
        turn_id: str | None = None,
    ) -> dict[str, Any]:
        """Interrupt an active Codex turn."""
        self.ensure_started()
        target_turn_id = turn_id
        if not target_turn_id:
            with self._state_lock:
                target_turn_id = self._latest_turn_by_thread.get(thread_id)
        if not target_turn_id:
            raise AppServerError(f"No known turn for thread '{thread_id}'.")

        self._rpc_call("turn/interrupt", {"threadId": thread_id, "turnId": target_turn_id})
        return {
            "thread_id": thread_id,
            "turn_id": target_turn_id,
            "interrupt_requested": True,
        }

    def get_turn_status(
        self,
        thread_id: str,
        turn_id: str | None = None,
        wait_seconds: float = 0.0,
    ) -> TurnState:
        """Retrieve current TurnState (optionally waiting up to wait_seconds for completion)."""
        with self._state_lock:
            target_turn_id = turn_id or self._latest_turn_by_thread.get(thread_id)
            if not target_turn_id:
                raise AppServerError(f"No tracked turns found for thread '{thread_id}'.")
            state = self._turns.get((thread_id, target_turn_id))
            if state is None:
                raise AppServerError(
                    f"Turn '{target_turn_id}' not found for thread '{thread_id}'."
                )

        if wait_seconds > 0:
            state.done_event.wait(timeout=wait_seconds)
        return state

    def list_threads(
        self,
        cwd: str | None = None,
        limit: int = 20,
        search_term: str | None = None,
    ) -> list[dict[str, Any]]:
        """List recent Codex threads stored locally."""
        self.ensure_started()
        params: dict[str, Any] = {"limit": limit}
        if cwd:
            params["cwd"] = cwd
        if search_term:
            params["searchTerm"] = search_term

        res = self._rpc_call("thread/list", params)
        raw_threads: Sequence[dict[str, Any]] = res.get("data") or []
        threads: list[dict[str, Any]] = []
        with self._state_lock:
            for raw in raw_threads:
                thread_id = raw.get("id")
                thread = {
                    "id": thread_id,
                    "name": raw.get("name"),
                    "preview": raw.get("preview"),
                    "cwd": raw.get("cwd"),
                    "model": raw.get("model"),
                    "updated_at": raw.get("updatedAt"),
                }
                status = raw.get("status")
                if isinstance(status, dict):
                    status = status.get("type")
                if isinstance(status, str) and (status := status.strip()):
                    thread["status"] = status
                turn_id = self._latest_turn_by_thread.get(thread_id)
                if turn_id and (state := self._turns.get((thread_id, turn_id))):
                    thread["active_turn_status"] = state.status
                threads.append(thread)
        return threads
