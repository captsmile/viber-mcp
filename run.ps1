# Start viber-mcp on Windows (SSE transport, for an agent on another machine).
# Claude Code on this PC doesn't need this — it starts the server itself over stdio.
# Requires: Python 3.10+, Viber Desktop running and signed in (window not minimized).
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not (Test-Path ".\.venv")) {
    python -m venv .venv
    .\.venv\Scripts\python -m pip install --upgrade pip
    .\.venv\Scripts\pip install -r requirements.txt
}
if (-not (Test-Path ".\config.json")) {
    Copy-Item config.example.json config.json
    Write-Host "Created config.json from config.example.json."
}
.\.venv\Scripts\python -m viber_mcp.server sse
