#!/usr/bin/env python3
"""Self-contained entry point for the LF5504 MCP stdio server.

Launch with::

    python <repo>/server/run_server.py

The server speaks newline-delimited JSON-RPC 2.0 (MCP) on stdin/stdout and
uses only the Python standard library (Python 3.10+; developed/tested on
Python 3.13).  All configuration comes from environment variables documented
in ``docs/DESIGN.md`` section 6::

    LF5504_MOCK=1                 built-in simulated bridge (no hardware)
    LF5504_MCP_ENABLE_MOTION=1    allow action tools (default: read-only)
    LF5504_DOPE_DIR=<dir>         DynamicExpert directory (real mode, required)
    LF5504_BRIDGE_EXE=<exe>       default <repo>/bridge/bin/DoPEBridge.exe
    LF5504_WORKDIR=<dir>          default <repo>/runtime/sessions
    LF5504_MCP_LOG=<file>         optional log file (default: stderr)

stdout carries protocol JSON lines only; logs go to stderr or LF5504_MCP_LOG.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SERVER_DIR = Path(__file__).resolve().parent


def _bootstrap() -> None:
    """Make the sibling ``lf5504_mcp`` package importable from any working dir."""
    server_dir = str(_SERVER_DIR)
    if server_dir not in sys.path:
        sys.path.insert(0, server_dir)


def main() -> int:
    _bootstrap()
    from lf5504_mcp.mcp_server import main as run_mcp_server

    return run_mcp_server()


if __name__ == "__main__":
    raise SystemExit(main())
