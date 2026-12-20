#requires -RunAsAdministrator
[CmdletBinding()]
param(
    [string]$InstallDirectory = "$env:ProgramData\TrackPrinter",
    [string]$PrinterLogUrl = "https://192.168.1.55/hp/device/JobLogReport/Edit?jsAnchor=JobLogReportViewSectionId",
    [switch]$PreserveSpoolCapture
)

$ErrorActionPreference = "Stop"
$configPath = Join-Path $InstallDirectory "autostart-secrets.json"
$runnerPath = Join-Path $InstallDirectory "run_windows_autostart.ps1"
$appPath = Join-Path $InstallDirectory "app.py"

if (-not (Test-Path -LiteralPath $appPath)) {
    throw "app.py was not found in $InstallDirectory. Install the application files first."
}
if (-not (Test-Path -LiteralPath $runnerPath)) {
    throw "run_windows_autostart.ps1 was not found in $InstallDirectory. Copy the updated application files first."
}

$parsedUrl = $null
if (-not [Uri]::TryCreate($PrinterLogUrl, [UriKind]::Absolute, [ref]$parsedUrl) -or
    $parsedUrl.Scheme -notin @("http", "https")) {
    throw "PrinterLogUrl must be an absolute HTTP or HTTPS URL."
}

$pythonLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
if ($pythonLauncher) {
    $pythonOutput = & $pythonLauncher.Source -3 -c "import sys; print(sys.executable)"
    if ($LASTEXITCODE -ne 0) {
        throw "Python 3 could not be resolved using the py launcher."
    }
    $pythonPath = ($pythonOutput | Select-Object -Last 1).Trim()
} else {
    $pythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue
    if (-not $pythonCommand) {
        throw "Python 3 is required."
    }
    $pythonOutput = & $pythonCommand.Source -c "import sys; print(sys.executable)"
    if ($LASTEXITCODE -ne 0) {
        throw "Python could not be resolved."
    }
    $pythonPath = ($pythonOutput | Select-Object -Last 1).Trim()
}
if (-not (Test-Path -LiteralPath $pythonPath)) {
    throw "The resolved Python executable was not found: $pythonPath"
}

$secrets = [ordered]@{
    log_url = $PrinterLogUrl
    python_executable = $pythonPath
}
$temporaryPath = "$configPath.tmp"
$secrets | ConvertTo-Json | Set-Content -LiteralPath $temporaryPath -Encoding UTF8
Move-Item -LiteralPath $temporaryPath -Destination $configPath -Force

& icacls.exe $configPath /inheritance:r /grant:r "*S-1-5-18:F" "*S-1-5-32-544:F" | Out-Host
if ($LASTEXITCODE -ne 0) {
    throw "Could not restrict access to the autostart configuration file."
}

$taskName = "TrackPrinter-HP-JobLog"
$action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" `
    -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$runnerPath`""
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null

$spoolTask = Get-ScheduledTask -TaskName "TrackPrinter-Spool-Capture" -ErrorAction SilentlyContinue
if ($spoolTask -and -not $PreserveSpoolCapture) {
    if ($spoolTask.State -eq "Running") {
        Stop-ScheduledTask -TaskName "TrackPrinter-Spool-Capture"
    }
    Disable-ScheduledTask -TaskName "TrackPrinter-Spool-Capture" | Out-Null
}

$listener = Get-NetTCPConnection -LocalPort 8080 -State Listen -ErrorAction SilentlyContinue
if ($listener) {
    Write-Host "Autostart is registered. Port 8080 is already in use; close the existing app, then run Start-ScheduledTask -TaskName '$taskName'."
} else {
    Start-ScheduledTask -TaskName $taskName
    Write-Host "Autostart is registered. Open the dashboard and sign in with the printer password."
}
Write-Host "Dashboard output and errors: $(Join-Path $InstallDirectory 'hp-poller.log')"
