"""Tests for bridge command-line and environment configuration."""

import os
import unittest
from unittest.mock import patch

from codex_mcp_bridge.cli import build_config_from_args


class TestCliConfig(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_model_and_effort_unset(self) -> None:
        config = build_config_from_args([])
        self.assertIsNone(config.default_model)
        self.assertIsNone(config.default_effort)

    @patch.dict(
        os.environ, {"CODEX_DEFAULT_MODEL": "env-model", "CODEX_DEFAULT_EFFORT": "low"}, clear=True
    )
    def test_model_and_effort_environment_defaults(self) -> None:
        config = build_config_from_args([])
        self.assertEqual(config.default_model, "env-model")
        self.assertEqual(config.default_effort, "low")

    @patch.dict(
        os.environ, {"CODEX_DEFAULT_MODEL": "env-model", "CODEX_DEFAULT_EFFORT": "low"}, clear=True
    )
    def test_model_and_effort_flags_override_environment(self) -> None:
        config = build_config_from_args(["--model", "cli-model", "--effort", "xhigh"])
        self.assertEqual(config.default_model, "cli-model")
        self.assertEqual(config.default_effort, "xhigh")
