"""Ultra-fast pure-stdlib entrypoint for Antigravity & Claude Code lifecycle hooks.

Executes in <15ms with zero venv overhead so it never slows down the agent loop.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))


def main() -> int:
    raw = sys.stdin.read()
    try:
        from agent_board_mcp.hooks import handle_hook_payload

        payload = json.loads(raw) if raw.strip() else {}
        out = handle_hook_payload(payload if isinstance(payload, dict) else {})
    except Exception:
        out = {}
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
