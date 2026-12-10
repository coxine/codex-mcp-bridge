"""MCP Server (powered by official `mcp` v2 SDK) for Codex app-server orchestration."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import json
from typing import Literal, TypeVar

import anyio
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from .app_server import AppServerError, CodexAppServerClient
from .models import BridgeConfig
from .summarizer import format_turn_summary

SandboxLiteral = Literal["read-only", "workspace-write", "danger-full-access"]
ApprovalLiteral = Literal["untrusted", "on-request", "never"]
_T = TypeVar("_T")


def _strip_optional(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        raise ToolError(f"'{name}' must not be empty.")
    return value


async def _run_codex(fn: Callable[[], _T]) -> _T:
    """Run a blocking Codex client call in a worker thread and convert errors to ToolError."""
    try:
        return await anyio.to_thread.run_sync(fn)
    except AppServerError as exc:
        raise ToolError(str(exc)) from exc


def create_mcp_server(
    config: BridgeConfig,
    client: CodexAppServerClient | None = None,
) -> MCPServer:
    """Build and configure an MCPServer exposing Codex orchestration tools."""
    codex = client or CodexAppServerClient(config)

    @asynccontextmanager
    async def _lifespan(_server: MCPServer) -> AsyncIterator[None]:
        try:
            yield
        finally:
            codex.close()

    mcp = MCPServer(
        name="codex-mcp-bridge",
        version=__version__,
        instructions=(
            "Orchestrate local OpenAI Codex app-server threads cleanly. "
            "Returns concise summaries without noisy delta streams."
        ),
        lifespan=_lifespan,
    )

    @mcp.tool()
    async def codex_start(
        prompt: str,
        cwd: str | None = None,
        model: str | None = None,
        sandbox: SandboxLiteral | None = None,
        approval_policy: ApprovalLiteral | None = None,
        developer_instructions: str | None = None,
        wait_seconds: float | None = None,
        include_diff: bool = False,
        effort: str | None = None,
        include_command_bodies: bool = False,
    ) -> str:
        """Start a fresh Codex thread, optionally overriding the default model and reasoning effort."""
        if not prompt.strip():
            raise ToolError("'prompt' must not be empty.")
        model = _strip_optional(model, "model")
        effort = _strip_optional(effort, "effort")
        state = await _run_codex(
            lambda: codex.start_thread_and_turn(
                prompt=prompt,
                cwd=cwd,
                model=model,
                effort=effort,
                sandbox=sandbox,
                approval_policy=approval_policy,
                developer_instructions=developer_instructions,
                wait_seconds=wait_seconds,
            )
        )
        return format_turn_summary(
            state,
            include_diff=include_diff,
            max_diff_chars=config.max_diff_chars,
            include_command_bodies=include_command_bodies,
        )

    @mcp.tool()
    async def codex_continue(
        thread_id: str,
        prompt: str,
        cwd: str | None = None,
        model: str | None = None,
        wait_seconds: float | None = None,
        include_diff: bool = False,
        effort: str | None = None,
        sandbox: SandboxLiteral | None = None,
        approval_policy: ApprovalLiteral | None = None,
        include_command_bodies: bool = False,
    ) -> str:
        """Continue a Codex thread, auto-resuming as needed, with optional model, effort, and policy overrides."""
        if not thread_id.strip() or not prompt.strip():
            raise ToolError("'thread_id' and 'prompt' must not be empty.")
        model = _strip_optional(model, "model")
        effort = _strip_optional(effort, "effort")
        state = await _run_codex(
            lambda: codex.continue_thread(
                thread_id=thread_id,
                prompt=prompt,
                cwd=cwd,
                model=model,
                effort=effort,
                sandbox=sandbox,
                approval_policy=approval_policy,
                wait_seconds=wait_seconds,
            )
        )
        return format_turn_summary(
            state,
            include_diff=include_diff,
            max_diff_chars=config.max_diff_chars,
            include_command_bodies=include_command_bodies,
        )

    @mcp.tool()
    async def codex_fork(
        thread_id: str,
        prompt: str,
        cwd: str | None = None,
        wait_seconds: float | None = None,
        include_diff: bool = False,
        model: str | None = None,
        effort: str | None = None,
        sandbox: SandboxLiteral | None = None,
        approval_policy: ApprovalLiteral | None = None,
        include_command_bodies: bool = False,
    ) -> str:
        """Fork a Codex thread and run a turn with optional model, effort, and policy overrides."""
        if not thread_id.strip() or not prompt.strip():
            raise ToolError("'thread_id' and 'prompt' must not be empty.")
        model = _strip_optional(model, "model")
        effort = _strip_optional(effort, "effort")
        state = await _run_codex(
            lambda: codex.fork_thread_and_turn(
                thread_id=thread_id,
                prompt=prompt,
                cwd=cwd,
                model=model,
                effort=effort,
                sandbox=sandbox,
                approval_policy=approval_policy,
                wait_seconds=wait_seconds,
            )
        )
        return format_turn_summary(
            state,
            include_diff=include_diff,
            max_diff_chars=config.max_diff_chars,
            include_command_bodies=include_command_bodies,
        )

    @mcp.tool()
    async def codex_steer(
        thread_id: str,
        instruction: str,
        turn_id: str | None = None,
    ) -> str:
        """Inject mid-turn guidance into an actively running Codex turn without aborting it."""
        if not thread_id.strip() or not instruction.strip():
            raise ToolError("'thread_id' and 'instruction' must not be empty.")
        res = await _run_codex(
            lambda: codex.steer_turn(
                thread_id=thread_id,
                instruction=instruction,
                turn_id=turn_id,
            )
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    @mcp.tool()
    async def codex_status(
        thread_id: str,
        turn_id: str | None = None,
        wait_seconds: float = 0.0,
        include_diff: bool = False,
        include_command_bodies: bool = False,
    ) -> str:
        """Check status and concise results of a running or completed Codex turn."""
        if not thread_id.strip():
            raise ToolError("'thread_id' must not be empty.")
        state = await _run_codex(
            lambda: codex.get_turn_status(
                thread_id=thread_id,
                turn_id=turn_id,
                wait_seconds=wait_seconds,
            )
        )
        return format_turn_summary(
            state,
            include_diff=include_diff,
            max_diff_chars=config.max_diff_chars,
            include_command_bodies=include_command_bodies,
        )

    @mcp.tool()
    async def codex_interrupt(
        thread_id: str,
        turn_id: str | None = None,
    ) -> str:
        """Gracefully interrupt an actively running Codex turn."""
        if not thread_id.strip():
            raise ToolError("'thread_id' must not be empty.")
        res = await _run_codex(
            lambda: codex.interrupt_turn(thread_id=thread_id, turn_id=turn_id)
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    @mcp.tool()
    async def codex_list_threads(
        cwd: str | None = None,
        limit: int = 20,
        search_term: str | None = None,
    ) -> str:
        """List recent local Codex threads to recover thread IDs across restarts."""
        threads = await _run_codex(
            lambda: codex.list_threads(cwd=cwd, limit=limit, search_term=search_term)
        )
        return json.dumps({"threads": threads}, ensure_ascii=False, indent=2)

    return mcp
