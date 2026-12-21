#requires -RunAsAdministrator
[CmdletBinding()]
param(
    [string]$InstallDirectory = "$env:ProgramData\TrackPrinter",
    [int]$Port = 2019
)

$ErrorActionPreference = "Stop"
$configPath = Join-Path $InstallDirectory "autostart-secrets.json"
$runnerPath = Join-Path $InstallDirectory "run_windows_autostart.ps1"
if (-not (Test-Path -LiteralPath (Join-Path $InstallDirectory "app.py"))) { throw "app.py was not found in $InstallDirectory." }
if (-not (Test-Path -LiteralPath $runnerPath)) { throw "run_windows_autostart.ps1 was not found in $InstallDirectory." }

# Find Python 3 (stderr warnings from python/py must not stop the script)
$pythonPath = $null
$previousPreference = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$probe = "import sys; print(sys.executable if sys.version_info[0] == 3 else '')"
foreach ($candidate in @(@("py.exe", "-3"), @("python.exe"), @("python3.exe"))) {
    $cmd = Get-Command $candidate[0] -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $cmd) { continue }
    $pyArgs = @($candidate | Select-Object -Skip 1) + @("-c", $probe)
    try { $out = & $cmd.Source @pyArgs 2>$null } catch { $out = $null }
    if ($out) {
        $path = ([string]($out | Select-Object -Last 1)).Trim()
        if ($path -and (Test-Path -LiteralPath $path)) { $pythonPath = $path; break }
    }
}
$ErrorActionPreference = $previousPreference
if (-not $pythonPath) { throw "Python 3 was not found. Install Python 3 for all users and run the installer again." }
Write-Host "      Python: $pythonPath"

# The scan folder is shared from this machine: give the app its local path (SYSTEM reads it directly)
$scanDir = ""
foreach ($share in @(Get-SmbShare -ErrorAction SilentlyContinue | Where-Object { $_.Path -and $_.Name -notmatch '\$$' })) {
    $candidate = Join-Path $share.Path "Scan Folder"
    if (Test-Path -LiteralPath $candidate -PathType Container) { $scanDir = $candidate; break }
}
if ($scanDir) { Write-Host "      Scan folder: $scanDir" } else { Write-Host "      Scan folder: not found locally (names still come from the printer)" }

$config = [ordered]@{ python_executable = $pythonPath; port = $Port; scan_dir = $scanDir }
$config | ConvertTo-Json | Set-Content -LiteralPath $configPath -Encoding ASCII

# Runs as SYSTEM when Windows boots - nobody has to sign in or start it by hand
$taskName = "TrackPrinter-HP-JobLog"
$action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" `
    -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$runnerPath`"" `
    -WorkingDirectory $InstallDirectory
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null

# The old spool-capture task is not used any more
$spoolTask = Get-ScheduledTask -TaskName "TrackPrinter-Spool-Capture" -ErrorAction SilentlyContinue
if ($spoolTask) {
    Stop-ScheduledTask -TaskName "TrackPrinter-Spool-Capture" -ErrorAction SilentlyContinue
    Disable-ScheduledTask -TaskName "TrackPrinter-Spool-Capture" | Out-Null
}

Start-ScheduledTask -TaskName $taskName
Start-Sleep -Seconds 4
if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) {
    Write-Host "      Track Printer is running on http://127.0.0.1:$Port"
} else {
    Write-Host "      Task started, but port $Port is not listening yet. Check $(Join-Path $InstallDirectory 'hp-poller.log')"
}
