"""Pure-stdlib CLI runner for Roshi's Agent Board MCP (waiter, daemon, messaging, bifurcation)."""

from __future__ import annotations

import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from agent_board_mcp.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
