[CmdletBinding()]
param(
    [string]$InstallDirectory = "$env:ProgramData\TrackPrinter",
    [string]$PrinterLogUrl = "https://192.168.1.55/hp/device/JobLogReport/Edit?jsAnchor=JobLogReportViewSectionId"
)

$ErrorActionPreference = "Stop"

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    $windowsPowerShell = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
    $argumentParts = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ('"{0}"' -f $PSCommandPath))
    if ($PSBoundParameters.ContainsKey("InstallDirectory")) {
        $argumentParts += @("-InstallDirectory", ('"{0}"' -f $InstallDirectory))
    }
    if ($PSBoundParameters.ContainsKey("PrinterLogUrl")) {
        $argumentParts += @("-PrinterLogUrl", ('"{0}"' -f $PrinterLogUrl))
    }
    $elevated = Start-Process -FilePath $windowsPowerShell -Verb RunAs `
        -ArgumentList ($argumentParts -join " ") -Wait -PassThru
    exit $elevated.ExitCode
}

$sourceDirectory = $PSScriptRoot
$applicationFiles = @(
    "app.py",
    "approval_engine.py",
    "configure_windows_autostart.ps1",
    "run_windows_autostart.ps1",
    "start_windows_server.ps1"
)
$missingFiles = @(
    $applicationFiles |
        ForEach-Object { Join-Path $sourceDirectory $_ } |
        Where-Object { -not (Test-Path -LiteralPath $_ -PathType Leaf) }
)
$logoSource = Join-Path $sourceDirectory "assets\delton-logo.png"
if (-not (Test-Path -LiteralPath $logoSource -PathType Leaf)) {
    $missingFiles += $logoSource
}
if ($missingFiles.Count -gt 0) {
    throw "Required application files are missing:`n  $($missingFiles -join "`n  ")`nExtract the complete project folder and run this installer again."
}

$pythonLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
$pythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue
if (-not $pythonLauncher -and -not $pythonCommand) {
    throw "Python 3 is required. Install Python 3, then run this installer again."
}
if ($pythonLauncher) {
    & $pythonLauncher.Source -3 -c "import sys; raise SystemExit(sys.version_info.major != 3)"
} else {
    & $pythonCommand.Source -c "import sys; raise SystemExit(sys.version_info.major != 3)"
}
if ($LASTEXITCODE -ne 0) {
    throw "Python 3 could not be started. Install Python 3, then run this installer again."
}

$taskName = "TrackPrinter-HP-JobLog"
$existingTask = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existingTask -and $existingTask.State -eq "Running") {
    Stop-ScheduledTask -TaskName $taskName
}

$assetsDirectory = Join-Path $InstallDirectory "assets"
New-Item -ItemType Directory -Force -Path $InstallDirectory, $assetsDirectory,
    (Join-Path $InstallDirectory "files"), (Join-Path $InstallDirectory "pending") | Out-Null

foreach ($file in $applicationFiles) {
    $source = Join-Path $sourceDirectory $file
    $destination = Join-Path $InstallDirectory $file
    if ([System.IO.Path]::GetFullPath($source) -ine [System.IO.Path]::GetFullPath($destination)) {
        Copy-Item -LiteralPath $source -Destination $destination -Force
    }
}

$logoDestination = Join-Path $assetsDirectory "delton-logo.png"
if ([System.IO.Path]::GetFullPath($logoSource) -ine [System.IO.Path]::GetFullPath($logoDestination)) {
    Copy-Item -LiteralPath $logoSource -Destination $logoDestination -Force
}

$userName = [Security.Principal.WindowsIdentity]::GetCurrent().Name
& icacls.exe $InstallDirectory /inheritance:r /grant:r `
    "SYSTEM:(OI)(CI)F" "BUILTIN\Administrators:(OI)(CI)F" "${userName}:(OI)(CI)M" /T /C | Out-Host
if ($LASTEXITCODE -ne 0) {
    throw "Could not secure the application directory permissions."
}

$configureScript = Join-Path $InstallDirectory "configure_windows_autostart.ps1"
& $configureScript -InstallDirectory $InstallDirectory -PrinterLogUrl $PrinterLogUrl -PreserveSpoolCapture

$registeredTask = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if (-not $registeredTask) {
    throw "The Windows startup task was not registered."
}

Write-Host ""
Write-Host "Track Printer is installed and configured to start when Windows boots."
Write-Host "Dashboard: http://127.0.0.1:8080"
Write-Host "Application files: $InstallDirectory"
Write-Host "Task log: $(Join-Path $InstallDirectory 'hp-poller.log')"
Write-Host "The printer IP and password are not saved. Enter them on the dashboard after each reboot to start collecting logs."
Write-Host "This installer does not configure Windows printer sharing or install a printer driver."
