"""Fake Codex app-server subprocess speaking codex-cli 0.166.0 JSON-RPC 2.0 for tests."""

import json
import sys
import time
from uuid import uuid4


TRACKED_METHODS = {"thread/start", "thread/resume", "thread/fork", "turn/start"}
FAILED_COMMAND = "python3 - <<'PY'\nprint('example')\nraise SystemExit(1)\nPY"
FAILED_OUTPUT = "\n".join(f"error line {i}" for i in range(1, 31))


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main(request_log=None):
    thread_counter = 0
    active_turn = None

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if req_id is None:
            continue

        if request_log is not None and method in TRACKED_METHODS:
            with open(request_log, "a", encoding="utf-8") as log:
                log.write(json.dumps({"method": method, "params": params}) + "\n")

        if method == "initialize":
            emit({"jsonrpc": "2.0", "id": req_id, "result": {"userAgent": "fake-codex/0.166.0"}})
            continue

        if method == "thread/start":
            thread_counter += 1
            tid = f"thr_{thread_counter}"
            cwd = params.get("cwd") or "/tmp/ws"
            emit(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "thread": {"id": tid, "cwd": cwd},
                        "cwd": cwd,
                        "model": "gpt-test",
                        "modelProvider": "openai",
                        "sandbox": {"type": params.get("sandbox") or "workspace-write"},
                        "approvalPolicy": params.get("approvalPolicy") or "on-request",
                    },
                }
            )
            continue

        if method == "thread/resume":
            tid = params["threadId"]
            cwd = params.get("cwd") or "/tmp/ws"
            emit(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "thread": {"id": tid, "cwd": cwd},
                        "cwd": cwd,
                        "model": "gpt-test",
                        "modelProvider": "openai",
                        "sandbox": {"type": "workspace-write"},
                        "approvalPolicy": "on-request",
                    },
                }
            )
            continue

        if method == "thread/fork":
            thread_counter += 1
            tid = f"thr_fork_{thread_counter}"
            cwd = params.get("cwd") or "/tmp/ws"
            emit(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "thread": {"id": tid, "cwd": cwd, "forkedFromId": params["threadId"]},
                        "cwd": cwd,
                        "model": "gpt-test",
                        "modelProvider": "openai",
                        "sandbox": {"type": "workspace-write"},
                        "approvalPolicy": "on-request",
                    },
                }
            )
            continue

        if method == "thread/list":
            emit(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "data": [
                            {
                                "id": "thr_1",
                                "name": "auth refactor",
                                "preview": "Refactor auth",
                                "cwd": "/tmp/ws",
                                "model": "gpt-test",
                                "updatedAt": 1700000000,
                                "status": (
                                    {"type": "active", "activeFlags": ["waitingOnApproval"]}
                                    if active_turn and active_turn[0] == "thr_1"
                                    else {"type": "idle"}
                                ),
                            },
                            {"id": "unloaded", "status": "notLoaded"},
                            {"id": "errored", "status": {"type": "systemError"}},
                            {"id": "legacy"},
                        ]
                    },
                }
            )
            continue

        if method == "turn/start":
            tid = params["threadId"]
            turn_id = f"turn_{uuid4().hex}"
            prompt = params["input"][0]["text"]
            emit({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": turn_id, "status": "inProgress", "items": []}}})
            emit({"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "inProgress", "items": []}}})

            if "slow" in prompt:
                active_turn = (tid, turn_id)
                continue

            # Simulate noisy delta spam that the bridge must filter out.
            for chunk in ["Working ", "on ", "it..."]:
                emit({"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "itemId": "msg_1", "delta": chunk}})

            # Trigger an approval request if prompt requests dangerous command.
            if "danger" in prompt:
                emit({
                    "jsonrpc": "2.0",
                    "id": 9001,
                    "method": "item/commandExecution/requestApproval",
                    "params": {"threadId": tid, "turnId": turn_id, "itemId": "cmd_bad", "command": "rm -rf /", "cwd": "/tmp/ws"},
                })
                approval_resp = json.loads(sys.stdin.readline())
                decision = approval_resp["result"]["decision"]
                emit({
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {
                        "threadId": tid,
                        "turnId": turn_id,
                        "completedAtMs": 100,
                        "item": {"id": "msg_1", "type": "agentMessage", "text": f"Approval decision was: {decision}"},
                    },
                })
                emit({
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed", "durationMs": 50, "items": []}},
                })
                continue

            # Normal turn: simulate file change, passing command, failing command, diff, and final message.
            emit({
                "jsonrpc": "2.0",
                "method": "item/completed",
                "params": {
                    "threadId": tid,
                    "turnId": turn_id,
                    "completedAtMs": 100,
                    "item": {
                        "id": "cmd_ok",
                        "type": "commandExecution",
                        "command": "python3 -m unittest",
                        "cwd": "/tmp/ws",
                        "exitCode": 0,
                        "durationMs": 120,
                        "status": "completed",
                        "aggregatedOutput": "line1\nline2\nOK\n",
                    },
                },
            })
            emit({
                "jsonrpc": "2.0",
                "method": "item/completed",
                "params": {
                    "threadId": tid,
                    "turnId": turn_id,
                    "item": {
                        "id": "cmd_failed",
                        "type": "commandExecution",
                        "command": FAILED_COMMAND,
                        "exitCode": 1,
                        "status": "failed",
                        "aggregatedOutput": FAILED_OUTPUT,
                    },
                },
            })
            emit({
                "jsonrpc": "2.0",
                "method": "item/completed",
                "params": {
                    "threadId": tid,
                    "turnId": turn_id,
                    "completedAtMs": 110,
                    "item": {
                        "id": "fc_1",
                        "type": "fileChange",
                        "status": "completed",
                        "changes": [{"path": "app.py", "kind": {"type": "update"}, "diff": "@@ -1 +1 @@"}],
                    },
                },
            })
            emit({
                "jsonrpc": "2.0",
                "method": "turn/diff/updated",
                "params": {
                    "threadId": tid,
                    "turnId": turn_id,
                    "diff": "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-print('old')\n+print('hi')\n",
                },
            })
            emit({
                "jsonrpc": "2.0",
                "method": "item/completed",
                "params": {
                    "threadId": tid,
                    "turnId": turn_id,
                    "completedAtMs": 120,
                    "item": {"id": "msg_1", "type": "agentMessage", "text": f"Done: {prompt}"},
                },
            })
            emit({
                "jsonrpc": "2.0",
                "method": "turn/completed",
                "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed", "durationMs": 200, "items": []}},
            })
            continue

        if method == "turn/steer":
            tid = params["threadId"]
            turn_id = params["expectedTurnId"]
            inst = params["input"][0]["text"]
            emit({"jsonrpc": "2.0", "id": req_id, "result": {"turnId": turn_id}})
            emit({
                "jsonrpc": "2.0",
                "method": "item/completed",
                "params": {
                    "threadId": tid,
                    "turnId": turn_id,
                    "completedAtMs": 200,
                    "item": {"id": "msg_steer", "type": "agentMessage", "text": f"Steered with: {inst}"},
                },
            })
            emit({
                "jsonrpc": "2.0",
                "method": "turn/completed",
                "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed", "durationMs": 300, "items": []}},
            })
            active_turn = None
            continue

        if method == "turn/interrupt":
            tid = params["threadId"]
            turn_id = params["turnId"]
            emit({"jsonrpc": "2.0", "id": req_id, "result": {}})
            emit({
                "jsonrpc": "2.0",
                "method": "turn/completed",
                "params": {"threadId": tid, "turn": {"id": turn_id, "status": "interrupted", "durationMs": 80, "items": []}},
            })
            active_turn = None
            continue

        emit({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method {method}"}})


if __name__ == "__main__":
    main(*sys.argv[1:])
