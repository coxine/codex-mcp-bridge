"""End-to-end protocol tests for CodexAppServerClient and MCPServer."""

import asyncio
from functools import partial
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from mcp.server.mcpserver.exceptions import ToolError
from fake_app_server import FAILED_COMMAND, FAILED_OUTPUT

from codex_mcp_bridge.app_server import AppServerError, CodexAppServerClient
from codex_mcp_bridge.mcp_server import create_mcp_server
from codex_mcp_bridge.models import BridgeConfig

FAKE_SERVER_PATH = os.path.join(os.path.dirname(__file__), "fake_app_server.py")


def _fake_process_factory(_cmd: list[str], request_log: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-u", FAKE_SERVER_PATH, str(request_log)],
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
        request_dir = self.enterContext(TemporaryDirectory())
        self.request_log = Path(request_dir) / "requests.jsonl"
        self.config = BridgeConfig(
            codex_bin="codex",
            approval_mode="workspace_auto",
            default_wait_seconds=5.0,
            rpc_timeout_seconds=5.0,
        )
        self.client = CodexAppServerClient(
            self.config,
            process_factory=partial(_fake_process_factory, request_log=self.request_log),
        )

    def tearDown(self) -> None:
        self.client.close()

    def _recorded_options(self, *keys: str) -> list[tuple[str, dict]]:
        requests = []
        for line in self.request_log.read_text(encoding="utf-8").splitlines():
            request = json.loads(line)
            params = request["params"]
            options = {key: params[key] for key in keys if key in params}
            requests.append((request["method"], options))
        return requests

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
        self.assertEqual(resumed.agent_messages, ["Done: After restart"])
        self.assertNotEqual(resumed.turn_id, state.turn_id)
        with self.assertRaisesRegex(AppServerError, "not found"):
            self.client.get_turn_status(thread_id="thr_1", turn_id=state.turn_id)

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
            self.assertEqual(
                payload["diff_stat"],
                {
                    "files_changed": 1,
                    "insertions": 1,
                    "deletions": 1,
                    "files": [{"path": "app.py", "insertions": 1, "deletions": 1}],
                },
            )

            threads_res = await mcp.call_tool("codex_list_threads", {"limit": 5})
            threads_payload = json.loads(_extract_result_text(threads_res))
            self.assertEqual(threads_payload["threads"][0]["id"], "thr_1")

            with self.assertRaises(ToolError):
                await mcp.call_tool("codex_start", {"prompt": "   "})

        asyncio.run(_exercise())

    def test_mcp_command_body_option_on_all_turn_tools(self) -> None:
        mcp = create_mcp_server(self.config, client=self.client)

        async def _exercise() -> None:
            start = await mcp.call_tool("codex_start", {"prompt": "Start"})
            thread_id = json.loads(_extract_result_text(start))["thread_id"]
            for tool, params in (
                ("codex_start", {"prompt": "Start"}),
                ("codex_continue", {"thread_id": thread_id, "prompt": "Continue"}),
                ("codex_fork", {"thread_id": thread_id, "prompt": "Fork"}),
                ("codex_status", {"thread_id": thread_id}),
            ):
                for full in (False, True):
                    with self.subTest(tool=tool, include_command_bodies=full):
                        args = {**params, "include_command_bodies": True} if full else params
                        result = await mcp.call_tool(tool, args)
                        payload = json.loads(_extract_result_text(result))
                        self.assertNotIn("diff_preview", payload)
                        self.assertEqual(payload["diff_stat"]["files_changed"], 1)
                        success, failure = payload["commands_run"]
                        self.assertEqual(success["command"], "python3 -m unittest")
                        self.assertEqual(success["duration_ms"], 120)
                        self.assertNotIn("error_output_tail", success)
                        self.assertEqual(failure["exit_code"], 1)
                        if full:
                            self.assertEqual(success["output_tail"], "line1\nline2\nOK")
                            self.assertEqual(failure["command"], FAILED_COMMAND)
                            self.assertEqual(
                                failure["error_output_tail"],
                                "\n".join(FAILED_OUTPUT.splitlines()[-25:]),
                            )
                        else:
                            self.assertNotIn("output_tail", success)
                            self.assertEqual(failure["command"], "python3 - <<'PY' [+3 lines]")
                            self.assertEqual(
                                failure["error_output_tail"],
                                "\n".join(FAILED_OUTPUT.splitlines()[-10:]),
                            )

        asyncio.run(_exercise())

    def test_mcp_policy_overrides_on_start_continue_resume_and_fork(self) -> None:
        mcp = create_mcp_server(self.config, client=self.client)

        async def _exercise() -> None:
            start = await mcp.call_tool(
                "codex_start",
                {"prompt": "Start", "sandbox": "read-only", "approval_policy": "never"},
            )
            thread_id = json.loads(_extract_result_text(start))["thread_id"]
            await mcp.call_tool(
                "codex_continue",
                {
                    "thread_id": thread_id,
                    "prompt": "Continue with upgraded sandbox",
                    "sandbox": "danger-full-access",
                    "approval_policy": "on-request",
                },
            )
            await mcp.call_tool(
                "codex_continue",
                {"thread_id": thread_id, "prompt": "Change approval only", "approval_policy": "never"},
            )
            self.client.close()
            await mcp.call_tool(
                "codex_continue",
                {
                    "thread_id": thread_id,
                    "prompt": "Resume",
                    "sandbox": "workspace-write",
                    "approval_policy": "untrusted",
                },
            )
            await mcp.call_tool(
                "codex_fork",
                {
                    "thread_id": thread_id,
                    "prompt": "Fork read-only",
                    "sandbox": "read-only",
                    "approval_policy": "never",
                },
            )
            await mcp.call_tool("codex_fork", {"thread_id": thread_id, "prompt": "Fork with defaults"})
            await mcp.call_tool("codex_continue", {"thread_id": thread_id, "prompt": "Continue"})

        asyncio.run(_exercise())
        self.assertEqual(
            self._recorded_options("sandbox", "sandboxPolicy", "approvalPolicy"),
            [
                ("thread/start", {"sandbox": "read-only", "approvalPolicy": "never"}),
                ("turn/start", {"sandboxPolicy": {"type": "readOnly"}, "approvalPolicy": "never"}),
                ("turn/start", {"sandboxPolicy": {"type": "dangerFullAccess"}, "approvalPolicy": "on-request"}),
                ("turn/start", {"approvalPolicy": "never"}),
                ("thread/resume", {"sandbox": "workspace-write", "approvalPolicy": "untrusted"}),
                ("turn/start", {"sandboxPolicy": {"type": "workspaceWrite"}, "approvalPolicy": "untrusted"}),
                ("thread/fork", {"sandbox": "read-only", "approvalPolicy": "never"}),
                ("turn/start", {"sandboxPolicy": {"type": "readOnly"}, "approvalPolicy": "never"}),
                ("thread/fork", {}),
                ("turn/start", {}),
                ("turn/start", {}),
            ],
        )

    def test_mcp_list_threads_reports_server_and_tracked_turn_status(self) -> None:
        mcp = create_mcp_server(self.config, client=self.client)

        async def _list() -> dict:
            result = await mcp.call_tool("codex_list_threads", {})
            return {thread["id"]: thread for thread in json.loads(_extract_result_text(result))["threads"]}

        async def _exercise() -> None:
            threads = await _list()
            self.assertEqual(threads["thr_1"]["status"], "idle")
            self.assertEqual(threads["unloaded"]["status"], "notLoaded")
            self.assertEqual(threads["errored"]["status"], "systemError")
            self.assertNotIn("status", threads["legacy"])
            for thread in threads.values():
                self.assertNotIn("active_turn_status", thread)

            await mcp.call_tool("codex_start", {"prompt": "slow task", "wait_seconds": 0})
            active = (await _list())["thr_1"]
            self.assertEqual(active["status"], "active")
            self.assertEqual(active["active_turn_status"], "inProgress")

            await mcp.call_tool("codex_interrupt", {"thread_id": "thr_1"})
            interrupted = (await _list())["thr_1"]
            self.assertEqual(interrupted["status"], "idle")
            self.assertEqual(interrupted["active_turn_status"], "interrupted")

            self.client.close()
            self.assertNotIn("active_turn_status", (await _list())["thr_1"])

        asyncio.run(_exercise())

    def test_mcp_start_model_and_effort_overrides_and_defaults(self) -> None:
        self.config.default_model = "default-model"
        self.config.default_effort = "medium"
        mcp = create_mcp_server(self.config, client=self.client)

        async def _exercise() -> None:
            await mcp.call_tool(
                "codex_start", {"prompt": "Start", "model": " test-model ", "effort": " high "}
            )
            await mcp.call_tool("codex_start", {"prompt": "Use bridge defaults"})

        asyncio.run(_exercise())
        self.assertEqual(
            self._recorded_options("model", "effort"),
            [
                ("thread/start", {"model": "test-model"}),
                ("turn/start", {"model": "test-model", "effort": "high"}),
                ("thread/start", {"model": "default-model"}),
                ("turn/start", {"model": "default-model", "effort": "medium"}),
            ],
        )

    def test_client_normalizes_blank_model_and_effort(self) -> None:
        self.config.default_model = " default-model "
        self.config.default_effort = " medium "
        state = self.client.start_thread_and_turn(prompt="Use defaults", model=" ", effort="")

        self.client.close()
        self.client.continue_thread(state.thread_id, "Resume", model=" ", effort="\t")
        self.client.fork_thread_and_turn(state.thread_id, "Fork", model="", effort=" ")

        self.config.default_model = " "
        self.config.default_effort = ""
        self.client.start_thread_and_turn(prompt="Use Codex settings")

        self.assertEqual(
            self._recorded_options("model", "effort"),
            [
                ("thread/start", {"model": "default-model"}),
                ("turn/start", {"model": "default-model", "effort": "medium"}),
                ("thread/resume", {}),
                ("turn/start", {}),
                ("thread/fork", {}),
                ("turn/start", {}),
                ("thread/start", {}),
                ("turn/start", {}),
            ],
        )

    def test_mcp_continue_model_and_effort_before_and_after_restart(self) -> None:
        self.config.default_model = "default-model"
        self.config.default_effort = "medium"
        mcp = create_mcp_server(self.config, client=self.client)

        async def _exercise() -> None:
            start = await mcp.call_tool("codex_start", {"prompt": "Start"})
            thread_id = json.loads(_extract_result_text(start))["thread_id"]
            await mcp.call_tool(
                "codex_continue",
                {
                    "thread_id": thread_id,
                    "prompt": "Continue",
                    "model": " live-model ",
                    "effort": " low ",
                },
            )
            self.client.close()
            await mcp.call_tool(
                "codex_continue",
                {
                    "thread_id": thread_id,
                    "prompt": "Resume",
                    "model": " resume-model ",
                    "effort": " xhigh ",
                },
            )
            self.client.close()
            await mcp.call_tool(
                "codex_continue", {"thread_id": thread_id, "prompt": "Resume with thread settings"}
            )

        asyncio.run(_exercise())
        self.assertEqual(
            self._recorded_options("model", "effort"),
            [
                ("thread/start", {"model": "default-model"}),
                ("turn/start", {"model": "default-model", "effort": "medium"}),
                ("turn/start", {"model": "live-model", "effort": "low"}),
                ("thread/resume", {"model": "resume-model"}),
                ("turn/start", {"model": "resume-model", "effort": "xhigh"}),
                ("thread/resume", {}),
                ("turn/start", {}),
            ],
        )

    def test_mcp_fork_model_and_effort_overrides_and_omission(self) -> None:
        self.config.default_model = "default-model"
        self.config.default_effort = "medium"
        mcp = create_mcp_server(self.config, client=self.client)

        async def _exercise() -> None:
            start = await mcp.call_tool("codex_start", {"prompt": "Start"})
            thread_id = json.loads(_extract_result_text(start))["thread_id"]
            await mcp.call_tool(
                "codex_fork",
                {
                    "thread_id": thread_id,
                    "prompt": "Fork",
                    "model": " fork-model ",
                    "effort": " none ",
                },
            )
            await mcp.call_tool(
                "codex_fork", {"thread_id": thread_id, "prompt": "Fork with thread settings"}
            )

        asyncio.run(_exercise())
        self.assertEqual(
            self._recorded_options("model", "effort"),
            [
                ("thread/start", {"model": "default-model"}),
                ("turn/start", {"model": "default-model", "effort": "medium"}),
                ("thread/fork", {"model": "fork-model"}),
                ("turn/start", {"model": "fork-model", "effort": "none"}),
                ("thread/fork", {}),
                ("turn/start", {}),
            ],
        )

    def test_mcp_rejects_blank_model_and_effort(self) -> None:
        mcp = create_mcp_server(self.config, client=self.client)

        async def _exercise() -> None:
            for tool in ("codex_start", "codex_continue", "codex_fork"):
                args = {"prompt": "Test"}
                if tool != "codex_start":
                    args["thread_id"] = "thr_1"
                for parameter in ("model", "effort"):
                    for value in ("", " \t\n"):
                        with self.subTest(tool=tool, parameter=parameter, value=value):
                            with self.assertRaisesRegex(ToolError, f"'{parameter}' must not be empty"):
                                await mcp.call_tool(tool, {**args, parameter: value})

        asyncio.run(_exercise())
        self.assertFalse(self.request_log.exists())


if __name__ == "__main__":
    unittest.main()
