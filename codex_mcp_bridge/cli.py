"""CLI entrypoint for codex-mcp-bridge."""

import argparse
import logging
import os
import sys

from .mcp_server import create_mcp_server
from .models import BridgeConfig, normalize_optional_string, resolve_default_codex_bin


def _configure_logging(level_name: str, log_file: str | None) -> None:
    level = getattr(logging, level_name.upper(), logging.WARNING)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


def build_config_from_args(argv: list[str] | None = None) -> BridgeConfig:
    """Parse CLI arguments and environment variables into BridgeConfig."""
    parser = argparse.ArgumentParser(
        prog="codex-mcp-bridge",
        description="MCP stdio bridge for OpenAI Codex app-server.",
    )
    parser.add_argument("--codex-bin", default=resolve_default_codex_bin())
    parser.add_argument(
        "--approval-mode",
        default=os.environ.get("CODEX_APPROVAL_MODE", "workspace_auto"),
        choices=["workspace_auto", "auto_all", "strict"],
    )
    parser.add_argument(
        "--sandbox",
        default=os.environ.get("CODEX_DEFAULT_SANDBOX", "workspace-write"),
        choices=["read-only", "workspace-write", "danger-full-access"],
    )
    parser.add_argument(
        "--approval-policy",
        default=os.environ.get("CODEX_DEFAULT_APPROVAL_POLICY", "on-request"),
        choices=["untrusted", "on-request", "never"],
    )
    parser.add_argument(
        "--wait-seconds",
        type=float,
        default=float(os.environ.get("CODEX_DEFAULT_WAIT_SECONDS", "120")),
    )
    parser.add_argument("--model", default=os.environ.get("CODEX_DEFAULT_MODEL"))
    parser.add_argument("--effort", default=os.environ.get("CODEX_DEFAULT_EFFORT"))
    parser.add_argument("--log-level", default=os.environ.get("CODEX_LOG_LEVEL", "WARNING"))
    parser.add_argument("--log-file", default=os.environ.get("CODEX_LOG_FILE"))

    ns = parser.parse_args(argv)
    _configure_logging(ns.log_level, ns.log_file)
    return BridgeConfig(
        codex_bin=ns.codex_bin,
        approval_mode=ns.approval_mode,
        default_sandbox=ns.sandbox,
        default_approval_policy=ns.approval_policy,
        default_wait_seconds=ns.wait_seconds,
        default_model=normalize_optional_string(ns.model),
        default_effort=normalize_optional_string(ns.effort),
    )


def main(argv: list[str] | None = None) -> int:
    """Run the MCP stdio server."""
    config = build_config_from_args(argv)
    server = create_mcp_server(config=config)
    server.run(transport="stdio")
    return 0
