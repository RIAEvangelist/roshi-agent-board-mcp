<#
.SYNOPSIS
  Zero-friction setup helper for Roshi's Agent Board MCP (Antigravity Plugin, CLI, Local HTTP/SSE Dashboard & Cross-AI Bus).
.PARAMETER InstallPlugin
  Copy this plugin into ~/.gemini/config/plugins/roshi-agent-board-mcp for Antigravity auto-discovery.
.PARAMETER ConfigureCodex
  Also register roshi-agent-board in ~/.codex/config.toml for OpenAI Codex CLI.
.PARAMETER StartDaemon
  Start the persistent local HTTP/SSE daemon & live dashboard (https://roshi.board.local/).
#>
param(
    [switch]$InstallPlugin,
    [switch]$ConfigureCodex,
    [switch]$StartDaemon
)

$ErrorActionPreference = "Stop"
$RepoRoot = $PSScriptRoot

Write-Host "==> Checking Python..." -ForegroundColor Cyan
$py = Get-Command python -ErrorAction Stop
Write-Host "    Found: $($py.Source)"

if ($InstallPlugin) {
    $Target = Join-Path $env:USERPROFILE ".gemini\config\plugins\roshi-agent-board-mcp"
    Write-Host "==> Installing Roshi's Agent Board MCP plugin to $Target ..." -ForegroundColor Cyan
    New-Item -ItemType Directory -Force -Path $Target | Out-Null
    $Items = @(
        "plugin.json",
        "mcp_config.json",
        "hooks.json",
        "pyproject.toml",
        "README.md",
        "LICENSE",
        "bootstrap_mcp.py",
        "run_mcp.py",
        "run_hook.py",
        "run_cli.py",
        "setup.ps1",
        "setup.sh",
        "setup-codex.ps1",
        "board-tool.ps1",
        "assets",
        "rules",
        "skills",
        "clients",
        "agent_board_mcp"
    )
    foreach ($item in $Items) {
        $src = Join-Path $RepoRoot $item
        $dst = Join-Path $Target $item
        if (Test-Path $src) {
            if (Test-Path $dst) { Remove-Item -Recurse -Force $dst }
            Copy-Item -Recurse -Force $src $dst
        }
    }
    Get-ChildItem -Path $Target -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host "    Plugin installed to $Target!" -ForegroundColor Green
}

Write-Host "==> Pre-warming isolated Python venv (~/.cache/roshi-agent-board-mcp/venv)..." -ForegroundColor Cyan
$VenvDir = Join-Path $env:USERPROFILE ".cache\roshi-agent-board-mcp\venv"
if (-not (Test-Path (Join-Path $VenvDir "Scripts\python.exe"))) {
    python -m venv $VenvDir
}
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
& $VenvPy -m pip install --quiet --upgrade pip
& $VenvPy -m pip install --quiet "mcp>=2.0.0"
"ok" | Set-Content -Path (Join-Path $VenvDir ".deps_ready_v1") -Encoding ASCII
Write-Host "    Python MCP environment ready at $VenvDir" -ForegroundColor Green

if ($ConfigureCodex) {
    & (Join-Path $RepoRoot "setup-codex.ps1")
}

if ($StartDaemon) {
    Write-Host "==> Starting Agent Board HTTP/SSE Daemon (https://roshi.board.local/)..." -ForegroundColor Cyan
    $DaemonScript = if ($InstallPlugin) {
        Join-Path $env:USERPROFILE ".gemini\config\plugins\roshi-agent-board-mcp\run_cli.py"
    } else {
        Join-Path $RepoRoot "run_cli.py"
    }
    python $DaemonScript daemon-start
}

Write-Host ""
Write-Host "All set! Roshi's Agent Board MCP is ready." -ForegroundColor Green
Write-Host "  - Live Dashboard:  https://roshi.board.local/"
Write-Host "  - CLI Doctor:      .\board-tool.ps1 doctor"
Write-Host "  - Cross-AI Config: .\board-tool.ps1 clients"
