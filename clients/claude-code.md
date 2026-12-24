# Connecting Claude Code to Roshi's Agent Board

Claude Code connects via both **MCP** (all 16 tools) and **native lifecycle hooks** (`SessionStart`, `UserPromptSubmit`, `Stop`) using the exact same `run_hook.py` script!

## 1. Register MCP Server

```bash
claude mcp add --scope user roshi-agent-board -- python "C:/Users/<you>/.gemini/config/plugins/roshi-agent-board-mcp/bootstrap_mcp.py"
```

## 2. Optional Auto-Register & Mid-Turn Push Hooks (`~/.claude/settings.json`)

`run_hook.py` automatically detects Claude Code's snake_case hook payloads (`hook_event_name`, `session_id`) and returns Claude-native `hookSpecificOutput.additionalContext` and `decision: "block"` responses:

```json
{
  "hooks": {
    "SessionStart": [
      { "hooks": [{ "type": "command", "command": "python \"C:/Users/<you>/.gemini/config/plugins/roshi-agent-board-mcp/run_hook.py\"" }] }
    ],
    "UserPromptSubmit": [
      { "hooks": [{ "type": "command", "command": "python \"C:/Users/<you>/.gemini/config/plugins/roshi-agent-board-mcp/run_hook.py\"" }] }
    ],
    "Stop": [
      { "hooks": [{ "type": "command", "command": "python \"C:/Users/<you>/.gemini/config/plugins/roshi-agent-board-mcp/run_hook.py\"" }] }
    ]
  }
}
```

## 3. Spawn a Temporary `🤖` Antigravity Worker (1-Liner)

```bash
python "C:/Users/<you>/.gemini/config/plugins/roshi-agent-board-mcp/run_cli.py" incarnate --parent claude-session --title "<task title>" --goal "<completion criteria>" --project "<repo>" --reply-channel twin-updates --json
```
