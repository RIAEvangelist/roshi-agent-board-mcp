<#
.SYNOPSIS
  Register Roshi's Agent Board MCP in OpenAI Codex CLI (~/.codex/config.toml) without clobbering existing entries.
#>
param(
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$InstalledBootstrap = Join-Path $env:USERPROFILE ".gemini\config\plugins\roshi-agent-board-mcp\bootstrap_mcp.py"
$LocalBootstrap = Join-Path $PSScriptRoot "bootstrap_mcp.py"
$Bootstrap = if (Test-Path $InstalledBootstrap) { $InstalledBootstrap } else { $LocalBootstrap }
$BootstrapNorm = $Bootstrap -replace '\\', '/'

$CodexDir = Join-Path $env:USERPROFILE ".codex"
$ConfigPath = Join-Path $CodexDir "config.toml"

$Block = @"

[mcp_servers.roshi-agent-board]
command = "python"
args = ["$BootstrapNorm"]
startup_timeout_sec = 30
"@

if ($DryRun) {
    Write-Host "Would add to $ConfigPath :" -ForegroundColor Cyan
    Write-Host $Block
    exit 0
}

New-Item -ItemType Directory -Force -Path $CodexDir | Out-Null
$Existing = if (Test-Path $ConfigPath) { Get-Content -Raw -Path $ConfigPath } else { "" }

if ($Existing -match '\[mcp_servers\.roshi-agent-board\]') {
    Write-Host "roshi-agent-board is already configured in $ConfigPath" -ForegroundColor Yellow
    exit 0
}

Add-Content -Path $ConfigPath -Value $Block -Encoding UTF8
Write-Host "Added [mcp_servers.roshi-agent-board] to $ConfigPath!" -ForegroundColor Green
