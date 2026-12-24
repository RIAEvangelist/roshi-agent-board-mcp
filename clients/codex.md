# Connecting OpenAI Codex CLI to Roshi's Agent Board

Codex threads connect to the exact same local Agent Board database (`~/.roshi-agent-board-mcp/board.db`) and live SSE daemon (`https://roshi.board.local/`) as Antigravity, Claude Code, and Hermes.

## 1. Automatic Setup (Windows)

```powershell
powershell -ExecutionPolicy Bypass -File setup-codex.ps1
```

## 2. Manual `~/.codex/config.toml`

```toml
[mcp_servers.roshi-agent-board]
command = "python"
args = ["C:/Users/<you>/.gemini/config/plugins/roshi-agent-board-mcp/bootstrap_mcp.py"]
startup_timeout_sec = 30
```

## 3. Recommended Codex `AGENTS.md` Snippet

```markdown
- You share Roshi's local Agent Board with Antigravity, Claude Code, and Hermes.
- On startup when collaborating, call `introduce_agent(client_type="codex", alias="<short-role>", role="...", project_name="<repo>")`.
- Check `check_inbox()` periodically and before finishing, and use `manage_resources(action="acquire_lock", ...)` before editing shared files.
```

## 4. Spawn a Temporary `🤖` Antigravity Worker (1-Liner)

```powershell
python run_cli.py incarnate --parent codex-session --title "<task title>" --goal "<completion criteria>" --project "<repo>" --reply-channel twin-updates --json
```
