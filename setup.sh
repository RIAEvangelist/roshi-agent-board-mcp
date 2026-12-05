#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_PLUGIN=0
START_DAEMON=0

for arg in "$@"; do
  case "$arg" in
    --install-plugin) INSTALL_PLUGIN=1 ;;
    --start-daemon) START_DAEMON=1 ;;
  esac
done

echo "==> Checking Python..."
PYTHON_BIN="$(command -v python3 || command -v python)"
echo "    Found: $PYTHON_BIN"

if [ "$INSTALL_PLUGIN" -eq 1 ]; then
  TARGET="$HOME/.gemini/config/plugins/roshi-agent-board-mcp"
  echo "==> Installing Roshi's Agent Board MCP plugin to $TARGET ..."
  mkdir -p "$TARGET"
  for item in plugin.json mcp_config.json hooks.json pyproject.toml README.md LICENSE \
              bootstrap_mcp.py run_mcp.py run_hook.py run_cli.py setup.ps1 setup.sh \
              setup-codex.ps1 board-tool.ps1 assets rules skills clients agent_board_mcp; do
    if [ -e "$REPO_ROOT/$item" ]; then
      rm -rf "$TARGET/$item"
      cp -R "$REPO_ROOT/$item" "$TARGET/$item"
    fi
  done
  find "$TARGET" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
  echo "    Plugin installed!"
fi

VENV_DIR="$HOME/.cache/roshi-agent-board-mcp/venv"
if [ ! -x "$VENV_DIR/bin/python" ]; then
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi
"$VENV_DIR/bin/python" -m pip install --quiet --upgrade pip
"$VENV_DIR/bin/python" -m pip install --quiet "mcp>=2.0.0"
echo "ok" > "$VENV_DIR/.deps_ready_v1"
echo "    Python MCP environment ready at $VENV_DIR"

if [ "$START_DAEMON" -eq 1 ]; then
  "$PYTHON_BIN" "$REPO_ROOT/run_cli.py" daemon-start
fi

echo "Done! Dashboard: https://roshi.board.local/"
