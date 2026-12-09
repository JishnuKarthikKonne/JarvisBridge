<#
.SYNOPSIS
    Verifies JarvisBridge MCP stdio entrypoint and generates local connection snippets
    inside C:\Users\jishn\Projects\JarvisBridge ONLY. Never reads or modifies Jarvis.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\install-jarvis-connection.ps1
    powershell -ExecutionPolicy Bypass -File .\scripts\install-jarvis-connection.ps1 -CopyCommand
#>
[CmdletBinding()]
param(
    [switch]$SkipVerify,
    [switch]$CopyCommand
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$BridgeRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$ExePath = Join-Path $BridgeRoot '.venv\Scripts\jarvis-bridge.exe'
$EntryName = 'jarvisbridge'
$EntryArgs = @('mcp-stdio')
$SingleLineCommand = "$ExePath mcp-stdio"

if (-not (Test-Path -LiteralPath $ExePath)) {
    throw "JarvisBridge executable not found at '$ExePath'. Run 'uv venv; uv pip install -e .[dev]' first."
}

if (-not $SkipVerify) {
    Write-Host '[1/3] Running live MCP stdio verification (initialize -> list_tools -> bridge.health)...' -ForegroundColor Cyan
    $verifyJson = & $ExePath verify-stdio
    if ($LASTEXITCODE -ne 0) {
        throw "MCP stdio verification failed with exit code $LASTEXITCODE."
    }
    $verifyObj = $verifyJson | ConvertFrom-Json
    if (-not $verifyObj.ok) {
        throw 'MCP stdio verification returned ok=false.'
    }
    Write-Host "      Verified server '$($verifyObj.server_name)' v$($verifyObj.server_version) with $($verifyObj.tool_count) tools." -ForegroundColor Green
}

Write-Host '[2/3] Writing local extension manifests inside JarvisBridge only (Jarvis untouched)...' -ForegroundColor Cyan

$connectionManifest = [ordered]@{
    name = $EntryName
    display_name = 'JarvisBridge'
    transport = 'stdio'
    command = $ExePath
    args = $EntryArgs
    single_line_command = $SingleLineCommand
    http_fallback = 'http://127.0.0.1:8765/mcp'
}
$connectionPath = Join-Path $BridgeRoot 'jarvis-connection.json'
$connectionManifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $connectionPath -Encoding UTF8

$mcpManifest = [ordered]@{
    mcpServers = [ordered]@{
        jarvisbridge = [ordered]@{
            command = $ExePath
            args = $EntryArgs
        }
    }
}
$mcpPath = Join-Path $BridgeRoot '.mcp.json'
$mcpManifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $mcpPath -Encoding UTF8

Write-Host '[3/3] Exact Jarvis Connections entry (copy into Abilities > Connections > Connect an App):' -ForegroundColor Cyan
Write-Host ''
Write-Host "  Name                : $EntryName"
Write-Host '  Transport           : stdio'
Write-Host "  Command             : $ExePath"
Write-Host '  Args                : ["mcp-stdio"]'
Write-Host "  Single-line command : $SingleLineCommand"
Write-Host ''
Write-Host "Saved manifests:"
Write-Host "  - $connectionPath"
Write-Host "  - $mcpPath"
Write-Host "See docs\connections-entry.md for screenshot-free setup steps."

if ($CopyCommand) {
    Set-Clipboard -Value $SingleLineCommand
    Write-Host ''
    Write-Host "Copied single-line command to clipboard: $SingleLineCommand" -ForegroundColor Green
}
