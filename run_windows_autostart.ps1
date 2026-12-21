# Started by the TrackPrinter-HP-JobLog scheduled task. Keeps app.py running and logs its output.
$configPath = Join-Path $PSScriptRoot "autostart-secrets.json"
$appPath = Join-Path $PSScriptRoot "app.py"
$logPath = Join-Path $PSScriptRoot "hp-poller.log"

$config = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
$env:PORT = [string]$config.port
if (-not $env:PORT) { $env:PORT = "2019" }
if ($config.scan_dir) { $env:TRACKPRINTER_SCAN_DIR = [string]$config.scan_dir }
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"
Set-Location -LiteralPath $PSScriptRoot

while ($true) {
    Add-Content -LiteralPath $logPath -Value "==== $(Get-Date -Format s) starting Track Printer ====" -Encoding UTF8
    # cmd keeps python's UTF-8 output as-is and does not turn stderr into PowerShell errors
    & cmd.exe /c "`"$($config.python_executable)`" -u `"$appPath`" >> `"$logPath`" 2>&1"
    Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format s) Track Printer exited with code $LASTEXITCODE; restarting in 15 seconds." -Encoding UTF8
    Start-Sleep -Seconds 15
}
