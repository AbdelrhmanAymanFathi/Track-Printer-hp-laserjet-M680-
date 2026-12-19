$ErrorActionPreference = "Stop"
$secretPath = Join-Path $PSScriptRoot "autostart-secrets.json"
$appPath = Join-Path $PSScriptRoot "app.py"
$logPath = Join-Path $PSScriptRoot "hp-poller.log"

if (-not (Test-Path -LiteralPath $secretPath)) {
    throw "Autostart configuration was not found: $secretPath"
}
if (-not (Test-Path -LiteralPath $appPath)) {
    throw "app.py was not found: $appPath"
}

$secrets = Get-Content -LiteralPath $secretPath -Raw | ConvertFrom-Json

$env:LOG_URL = [string]$secrets.log_url
$env:TRACKPRINTER_DB = Join-Path $PSScriptRoot "jobs.db"
$env:TRACKPRINTER_PENDING_DIR = Join-Path $PSScriptRoot "pending"
$env:FILES_DIR = Join-Path $PSScriptRoot "files"
$env:PORT = "8080"

while ($true) {
    & ([string]$secrets.python_executable) $appPath >> $logPath 2>&1
    $exitCode = $LASTEXITCODE
    Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format s) Poller exited with code $exitCode; restarting in 15 seconds."
    Start-Sleep -Seconds 15
}
