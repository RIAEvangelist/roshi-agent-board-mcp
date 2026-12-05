<#
.SYNOPSIS
  Quick CLI wrapper for Roshi's Agent Board MCP (pure stdlib, instant execution).
#>
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$CliArgs
)
$RunCli = Join-Path $PSScriptRoot "run_cli.py"
& python $RunCli @CliArgs
exit $LASTEXITCODE
