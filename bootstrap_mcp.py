"""Zero-config stdlib bootstrapper for Roshi's Agent Board MCP server.

Creates a lightweight cached venv with only `mcp>=2.0.0`, keeping stdout
100% clean for MCP JSON-RPC.
"""

from __future__ import annotations

import os
import subprocess
import sys
import venv
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
REQUIREMENTS = ["mcp>=2.0.0"]


def _venv_python(venv_dir: Path) -> Path:
    if sys.platform == "win32":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _find_or_create_venv() -> Path:
    local_venv = PLUGIN_DIR / ".venv"
    if _venv_python(local_venv).exists():
        return _venv_python(local_venv)

    cache_root = Path(
        os.environ.get("AGENT_BOARD_MCP_VENV_DIR")
        or (Path.home() / ".cache" / "roshi-agent-board-mcp" / "venv")
    )
    py = _venv_python(cache_root)
    marker = cache_root / ".deps_ready_v1"

    if not py.exists() or not marker.exists():
        sys.stderr.write(f"[roshi-agent-board-mcp] Initializing Python environment at {cache_root}...\n")
        sys.stderr.flush()
        cache_root.parent.mkdir(parents=True, exist_ok=True)
        if not py.exists():
            venv.create(cache_root, with_pip=True)
        subprocess.run(
            [str(py), "-m", "pip", "install", "--quiet", *REQUIREMENTS],
            stdout=sys.stderr,
            stderr=sys.stderr,
            check=True,
        )
        marker.write_text("ok\n", encoding="utf-8")
        sys.stderr.write("[roshi-agent-board-mcp] Environment ready.\n")
        sys.stderr.flush()

    return py


def main() -> int:
    py = _find_or_create_venv()
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(PLUGIN_DIR) + (os.pathsep + existing_pp if existing_pp else "")
    return subprocess.call([str(py), str(PLUGIN_DIR / "run_mcp.py")], env=env)


if __name__ == "__main__":
    raise SystemExit(main())
