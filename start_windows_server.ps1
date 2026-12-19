$ErrorActionPreference = "Stop"
$app = Join-Path $PSScriptRoot "app.py"
if (-not (Test-Path -LiteralPath $app)) { throw "app.py was not found in $PSScriptRoot" }

$env:FILES_DIR = Join-Path $PSScriptRoot "files"
$env:TRACKPRINTER_DB = Join-Path $PSScriptRoot "jobs.db"
$env:TRACKPRINTER_PENDING_DIR = Join-Path $PSScriptRoot "pending"
if (-not $env:LOG_URL) {
    $env:LOG_URL = "https://192.168.1.55/hp/device/JobLogReport/Edit?jsAnchor=JobLogReportViewSectionId"
}

try {
    $pythonLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pythonLauncher) { & $pythonLauncher.Source -3 $app } else { & python.exe $app }
    if ($LASTEXITCODE -ne 0) { throw "Track Printer exited with code $LASTEXITCODE." }
} finally {
    Remove-Item Env:PRINTER_PASSWORD, Env:LOG_URL -ErrorAction SilentlyContinue
}
