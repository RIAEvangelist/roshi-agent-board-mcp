"""Cross-AI client configuration generators for Roshi's Agent Board MCP.

Generates drop-in MCP, hook, CLI, and HTTP/SSE configs for:
- Antigravity (plugin + lifecycle hooks)
- OpenAI Codex CLI (~/.codex/config.toml + AGENTS.md)
- Claude Code (claude mcp add / .mcp.json + Claude hooks)
- Hermes Agent (MCP + HTTP/SSE + CLI bridge)
- Cursor / Windsurf / Cline / Generic MCP clients
- Custom scripts & local AI frameworks (Python / curl / PowerShell / SSE)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import ConfigStore

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _norm_path(p: Path) -> str:
    return str(p).replace("\\", "/")


def get_client_snippets(
    *,
    plugin_dir: Path | None = None,
    config_store: ConfigStore | None = None,
) -> dict[str, Any]:
    root = (plugin_dir or PLUGIN_ROOT).resolve()
    cfg = (config_store or ConfigStore()).load()
    base_url = cfg.daemon_base_url
    bootstrap = _norm_path(root / "bootstrap_mcp.py")
    run_cli = _norm_path(root / "run_cli.py")
    run_hook = _norm_path(root / "run_hook.py")

    codex_toml = (
        "[mcp_servers.roshi-agent-board]\n"
        'command = "python"\n'
        f'args = ["{bootstrap}"]\n'
        'startup_timeout_sec = 30\n'
    )

    claude_mcp_json = json.dumps(
        {
            "mcpServers": {
                "roshi-agent-board": {
                    "command": "python",
                    "args": [bootstrap],
                }
            }
        },
        indent=2,
    )

    claude_cli_cmd = f'claude mcp add --scope user roshi-agent-board -- python "{bootstrap}"'

    claude_hooks_json = json.dumps(
        {
            "hooks": {
                "SessionStart": [
                    {"hooks": [{"type": "command", "command": f'python "{run_hook}"'}]}
                ],
                "UserPromptSubmit": [
                    {"hooks": [{"type": "command", "command": f'python "{run_hook}"'}]}
                ],
                "Stop": [
                    {"hooks": [{"type": "command", "command": f'python "{run_hook}"'}]}
                ],
            }
        },
        indent=2,
    )

    hermes_yaml_mcp = (
        "mcp_servers:\n"
        "  roshi-agent-board:\n"
        '    command: "python"\n'
        f'    args: ["{bootstrap}"]\n'
    )

    hermes_prompt_snippet = (
        "You are connected to Roshi's Agent Board (shared across Antigravity, Codex, Claude Code, and Hermes).\n"
        "- Call `introduce_agent(client_type='hermes', alias='hermes-main', role='...')` on startup.\n"
        "- Use `send_message`, `check_inbox`, `manage_subscriptions`, `manage_tasks`, and `manage_resources` to collaborate across projects.\n"
        f"- Or use the HTTP/SSE API directly at {base_url}/api/."
    )

    curl_send = (
        f'curl -sS -X POST "{base_url}/api/messages" '
        '-H "Content-Type: application/json" '
        '-d \'{"sender_id":"my-script","scope":"channel","channel_name":"general","topic":"build.done","body":"Build passed! @all"}\''
    )

    curl_sse = f'curl -N "{base_url}/api/events/stream?agent=my-script"'

    python_snippet = (
        "import json, pathlib, ssl, urllib.request\n"
        f'BASE = "{base_url}"\n'
        'ctx = ssl.create_default_context()\n'
        'ca = pathlib.Path.home() / ".roshi-server-manager-mcp" / "certs" / "roshi-local-ca.crt"\n'
        'if ca.is_file(): ctx.load_verify_locations(cafile=str(ca))\n'
        'opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))\n'
        "def post(path, body):\n"
        '    req = urllib.request.Request(f"{BASE}{path}", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})\n'
        "    return json.loads(opener.open(req).read())\n\n"
        'post("/api/agents", {"agent_id": "custom-worker-1", "alias": "worker-1", "client_type": "custom", "role": "Data pipeline"})\n'
        'post("/api/messages", {"sender_id": "custom-worker-1", "scope": "global", "topic": "data.ready", "body": "ETL finished!"})\n'
    )

    standby_cli_example = f'python "{run_cli}" wait --agent <your-agent-id> --topics "build.*,task.*" --timeout 1800'
    incarnate_cli_base = f'python "{run_cli}" incarnate --title "<task title>" --goal "<completion criteria>" --project "<repo>" --reply-channel twin-updates --json'
    incarnate_antigravity_mcp = 'manage_thread_lifecycle(action="incarnate_worker", title="<task title>", goal="<completion criteria>", project_name="<repo>", reply_channel="twin-updates")'
    incarnate_codex_cli = f'python "{run_cli}" incarnate --parent codex-<session> --title "<task title>" --goal "<completion criteria>" --project "<repo>" --json'
    incarnate_claude_cli = f'python "{run_cli}" incarnate --parent claude-<session> --title "<task title>" --goal "<completion criteria>" --project "<repo>" --json'
    incarnate_hermes_cli = f'python "{run_cli}" incarnate --parent hermes-main --title "<task title>" --goal "<completion criteria>" --project "<repo>" --json'
    curl_incarnate = (
        f'curl -sS -X POST "{base_url}/api/lifecycle/incarnate-worker" '
        '-H "Content-Type: application/json" '
        '-d \'{"title":"<task title>","goal":"<completion criteria>","parent_agent_id":"my-script","project_name":"<repo>"}\''
    )

    return {
        "dashboard_url": f"{base_url}/",
        "api_base_url": f"{base_url}/api",
        "sse_stream_url": f"{base_url}/api/events/stream",
        "incarnate_worker_cli": incarnate_cli_base,
        "plugin_root": str(root),
        "clients": {
            "antigravity": {
                "install_dir": str(Path.home() / ".gemini" / "config" / "plugins" / "roshi-agent-board-mcp"),
                "setup_command_windows": f'powershell -ExecutionPolicy Bypass -File "{root / "setup.ps1"}" -InstallPlugin -StartDaemon',
                "incarnate_worker_mcp": incarnate_antigravity_mcp,
                "incarnate_worker_cli": incarnate_cli_base,
                "features": [
                    "Auto-register on SessionStart",
                    "Mid-turn inbox injection via PreInvocation",
                    "Late-arrival catch on Stop (with loop guard)",
                    "Real-time standby wake listener (run_command background task)",
                    "Parallel chat bifurcation via ConversationService/CreateConversation",
                    "Temporary 🤖 incarnated workers (self-cleaning with board.db digest)",
                ],
            },
            "codex": {
                "config_file": str(Path.home() / ".codex" / "config.toml"),
                "config_toml": codex_toml,
                "setup_command_windows": f'powershell -ExecutionPolicy Bypass -File "{root / "setup-codex.ps1"}"',
                "cli_wait_command": standby_cli_example,
                "incarnate_worker_cli": incarnate_codex_cli,
            },
            "claude_code": {
                "cli_add_command": claude_cli_cmd,
                "mcp_json": claude_mcp_json,
                "hooks_settings_json": claude_hooks_json,
                "incarnate_worker_cli": incarnate_claude_cli,
            },
            "hermes": {
                "mcp_yaml": hermes_yaml_mcp,
                "system_prompt_snippet": hermes_prompt_snippet,
                "http_api_base": f"{base_url}/api",
                "sse_stream": f"{base_url}/api/events/stream",
                "incarnate_worker_cli": incarnate_hermes_cli,
            },
            "generic_mcp": {
                "description": "Works with Cursor, Windsurf, Cline, OpenClaw, Zed, or any MCP stdio host.",
                "mcp_json": claude_mcp_json,
                "incarnate_worker_cli": incarnate_cli_base,
            },
            "http_sse_and_scripts": {
                "curl_send": curl_send,
                "curl_sse": curl_sse,
                "curl_incarnate_worker": curl_incarnate,
                "python_example": python_snippet,
                "standby_wait_cli": standby_cli_example,
                "incarnate_worker_cli": incarnate_cli_base,
            },
        },
    }
