"""End-to-end protocol tests for CodexAppServerClient and MCPServer."""

import asyncio
import json
import os
import subprocess
import sys
import unittest

from mcp.server.mcpserver.exceptions import ToolError

from codex_mcp_bridge.app_server import CodexAppServerClient
from codex_mcp_bridge.mcp_server import create_mcp_server
from codex_mcp_bridge.models import BridgeConfig

FAKE_SERVER_PATH = os.path.join(os.path.dirname(__file__), "fake_app_server.py")


def _fake_process_factory(_cmd: list[str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-u", FAKE_SERVER_PATH],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )


def _extract_result_text(result) -> str:
    """Extract text payload from MCP CallToolResult."""
    return result.content[0].text


class TestAppServerAndMcp(unittest.TestCase):
    def setUp(self) -> None:
        self.config = BridgeConfig(
            codex_bin="codex",
            approval_mode="workspace_auto",
            default_wait_seconds=5.0,
            rpc_timeout_seconds=5.0,
        )
        self.client = CodexAppServerClient(self.config, process_factory=_fake_process_factory)

    def tearDown(self) -> None:
        self.client.close()

    def test_start_continue_fork_and_anti_noise(self) -> None:
        state = self.client.start_thread_and_turn(prompt="Implement feature X", cwd="/tmp/ws")
        self.assertEqual(state.status, "completed")
        self.assertEqual(state.thread_id, "thr_1")
        self.assertEqual(state.agent_messages, ["Done: Implement feature X"])
        self.assertEqual([(f.path, f.kind) for f in state.file_changes], [("app.py", "update")])
        self.assertEqual(state.commands[0].exit_code, 0)

        cont = self.client.continue_thread(thread_id="thr_1", prompt="Fix edge case")
        self.assertEqual(cont.status, "completed")
        self.assertEqual(cont.agent_messages[-1], "Done: Fix edge case")

        # Simulate daemon restart: continue_thread must auto-resume thread_id.
        self.client.close()
        resumed = self.client.continue_thread(thread_id="thr_1", prompt="After restart")
        self.assertEqual(resumed.status, "completed")
        self.assertEqual(resumed.agent_messages[-1], "Done: After restart")

        forked = self.client.fork_thread_and_turn(thread_id="thr_1", prompt="Try option B")
        self.assertTrue(forked.thread_id.startswith("thr_fork_"))
        self.assertEqual(forked.agent_messages[-1], "Done: Try option B")

    def test_bidirectional_approval_blocks_dangerous_command(self) -> None:
        state = self.client.start_thread_and_turn(prompt="Run danger cleanup", cwd="/tmp/ws")
        self.assertEqual(state.status, "completed")
        self.assertEqual(state.agent_messages[-1], "Approval decision was: decline")
        self.assertEqual(len(state.denied_approvals), 1)
        self.assertIn("rm -rf /", state.denied_approvals[0].summary)

    def test_async_steer_and_interrupt(self) -> None:
        slow = self.client.start_thread_and_turn(prompt="slow task 1", cwd="/tmp/ws", wait_seconds=0)
        self.assertEqual(slow.status, "inProgress")

        steer_res = self.client.steer_turn(thread_id=slow.thread_id, instruction="use v2 API")
        self.assertTrue(steer_res["steered"])

        done_state = self.client.get_turn_status(thread_id=slow.thread_id, wait_seconds=3.0)
        self.assertEqual(done_state.status, "completed")
        self.assertEqual(done_state.agent_messages[-1], "Steered with: use v2 API")

        slow2 = self.client.start_thread_and_turn(prompt="slow task 2", cwd="/tmp/ws", wait_seconds=0)
        int_res = self.client.interrupt_turn(thread_id=slow2.thread_id)
        self.assertTrue(int_res["interrupt_requested"])
        interrupted = self.client.get_turn_status(thread_id=slow2.thread_id, wait_seconds=3.0)
        self.assertEqual(interrupted.status, "interrupted")

    def test_mcp_server_tools_roundtrip(self) -> None:
        mcp = create_mcp_server(self.config, client=self.client)

        async def _exercise() -> None:
            tools = await mcp.list_tools()
            tool_names = {t.name for t in tools}
            self.assertEqual(
                tool_names,
                {
                    "codex_start",
                    "codex_continue",
                    "codex_fork",
                    "codex_steer",
                    "codex_status",
                    "codex_interrupt",
                    "codex_list_threads",
                },
            )

            start_res = await mcp.call_tool(
                "codex_start",
                {"prompt": "Build module", "cwd": "/tmp/ws", "include_diff": True},
            )
            payload = json.loads(_extract_result_text(start_res))
            self.assertFalse(start_res.is_error)
            self.assertEqual(payload["status"], "completed")
            self.assertEqual(payload["final_message"], "Done: Build module")
            self.assertIn("diff_preview", payload)

            threads_res = await mcp.call_tool("codex_list_threads", {"limit": 5})
            threads_payload = json.loads(_extract_result_text(threads_res))
            self.assertEqual(threads_payload["threads"][0]["id"], "thr_1")

            with self.assertRaises(ToolError):
                await mcp.call_tool("codex_start", {"prompt": "   "})

        asyncio.run(_exercise())


if __name__ == "__main__":
    unittest.main()
