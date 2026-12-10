"""Tests for command previews and unified diff statistics."""

import unittest

from codex_mcp_bridge.models import CommandRecord, FileChangeRecord, TurnState
from codex_mcp_bridge.summarizer import build_turn_payload


class TestSummarizer(unittest.TestCase):
    def test_command_previews_and_failed_outputs(self) -> None:
        state = TurnState(thread_id="thread", turn_id="turn")
        long_line = "python3 " + "x" * 200
        output = "\n".join(f"line {i}" for i in range(15))
        state.commands = [
            CommandRecord("1", long_line, exit_code=2, output_tail=output),
            CommandRecord("2", long_line + "\r\nnext\r\n", status="failed", output_tail="error"),
            CommandRecord("3", "pwd", exit_code=0, output_tail="/tmp/ws"),
            CommandRecord("4", ""),
        ]

        first, second, third, fourth = build_turn_payload(state)["commands_run"]
        self.assertEqual(first["command"], long_line[:157] + "...")
        self.assertTrue(second["command"].endswith("... [+1 lines]"))
        self.assertLessEqual(len(second["command"]), 160)
        self.assertEqual(second["command"].splitlines(), [second["command"]])
        self.assertEqual(first["error_output_tail"].splitlines(), output.splitlines()[-10:])
        self.assertEqual(second["error_output_tail"], "error")
        self.assertEqual(third, {"command": "pwd", "status": "completed", "exit_code": 0})
        self.assertEqual(fourth["command"], "")

    def test_diff_stat_counts_hunks_across_added_deleted_and_modified_files(self) -> None:
        state = TurnState(thread_id="thread", turn_id="turn")
        state.latest_diff = (
            "diff --git a/new file.txt b/new file.txt\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/new file.txt\t\n"
            "@@ -0,0 +1,2 @@\n"
            "+first\n"
            "+second\n"
            "\\ No newline at end of file\n"
            "diff --git a/removed.txt b/removed.txt\n"
            "deleted file mode 100644\n"
            "--- a/removed.txt\n"
            "+++ /dev/null\n"
            "@@ -1 +0,0 @@\n"
            "-gone\n"
            "diff --git a/changed.txt b/changed.txt\n"
            "--- a/changed.txt\n"
            "+++ b/changed.txt\n"
            "@@ -1,2 +1,2 @@ function()\n"
            " context\n"
            "--- looks like a file header\n"
            "+++ so does this\n"
            "@@ -6 +6,2 @@\n"
            "-before\n"
            "+after\n"
            "+another line\n"
        )
        expected = {
            "files_changed": 3,
            "insertions": 5,
            "deletions": 3,
            "files": [
                {"path": "new file.txt", "insertions": 2, "deletions": 0},
                {"path": "removed.txt", "insertions": 0, "deletions": 1},
                {"path": "changed.txt", "insertions": 3, "deletions": 2},
            ],
        }
        compact = build_turn_payload(state)
        self.assertEqual(compact["diff_stat"], expected)
        self.assertNotIn("diff_preview", compact)
        with_preview = build_turn_payload(state, include_diff=True, max_diff_chars=20)
        self.assertEqual(with_preview["diff_stat"], expected)
        self.assertEqual(
            with_preview["diff_preview"],
            state.latest_diff[:20] + f"\n... [truncated {len(state.latest_diff) - 20} chars]",
        )

    def test_diff_stat_handles_metadata_only_and_quoted_git_paths(self) -> None:
        state = TurnState(thread_id="thread", turn_id="turn")
        state.latest_diff = (
            "diff --git a/folder b/name b/folder b/name\n"
            "old mode 100644\n"
            "new mode 100755\n"
            'diff --git "a/caf\\303\\251.txt" "b/caf\\303\\251.txt"\n'
            '--- "a/caf\\303\\251.txt"\n'
            '+++ "b/caf\\303\\251.txt"\n'
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
            "diff --git a/old.bin b/new.bin\n"
            "similarity index 100%\n"
            "rename from old.bin\n"
            "rename to new.bin\n"
        ).replace("\n", "\r\n")
        self.assertEqual(
            build_turn_payload(state)["diff_stat"],
            {
                "files_changed": 3,
                "insertions": 1,
                "deletions": 1,
                "files": [
                    {"path": "folder b/name", "insertions": 0, "deletions": 0},
                    {"path": "café.txt", "insertions": 1, "deletions": 1},
                    {"path": "new.bin", "insertions": 0, "deletions": 0},
                ],
            },
        )

    def test_diff_stat_falls_back_to_unique_changed_paths(self) -> None:
        state = TurnState(thread_id="thread", turn_id="turn")
        self.assertNotIn("diff_stat", build_turn_payload(state))

        state.file_changes = [
            FileChangeRecord("a.txt", "add"),
            FileChangeRecord("a.txt", "add"),
            FileChangeRecord("a.txt", "update"),
            FileChangeRecord("b.txt", "delete"),
        ]
        payload = build_turn_payload(state)
        self.assertEqual(len(payload["changed_files"]), 3)
        self.assertEqual(
            payload["diff_stat"],
            {
                "files_changed": 2,
                "insertions": 0,
                "deletions": 0,
                "files": [
                    {"path": "a.txt", "insertions": 0, "deletions": 0},
                    {"path": "b.txt", "insertions": 0, "deletions": 0},
                ],
            },
        )
