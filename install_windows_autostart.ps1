[CmdletBinding()]
param(
    [string]$InstallDirectory = "$env:ProgramData\TrackPrinter",
    [int]$Port = 2019
)

$ErrorActionPreference = "Stop"

# Re-launch elevated if needed
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    $windowsPowerShell = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
    $arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -InstallDirectory `"$InstallDirectory`" -Port $Port"
    $elevated = Start-Process -FilePath $windowsPowerShell -Verb RunAs -ArgumentList $arguments -Wait -PassThru
    exit $elevated.ExitCode
}

$sourceDirectory = $PSScriptRoot
$installLog = Join-Path $sourceDirectory "install.log"
Start-Transcript -LiteralPath $installLog -Force | Out-Null
trap {
    Write-Host ""
    Write-Host "INSTALL FAILED: $_" -ForegroundColor Red
    Write-Host "Details were saved to $installLog"
    Stop-Transcript | Out-Null
    Read-Host "Press Enter to close"
    exit 1
}
$taskName = "TrackPrinter-HP-JobLog"
$applicationFiles = @("app.py", "approval_engine.py", "configure_windows_autostart.ps1", "run_windows_autostart.ps1", "start_windows_server.ps1")
# Data/config files carried over from the project folder so history is not lost
$dataFiles = @("people.txt", "work.txt", "personal.txt", "printer.pem")

Write-Host "Track Printer installer"
Write-Host "Source : $sourceDirectory"
Write-Host "Target : $InstallDirectory"

foreach ($file in $applicationFiles) {
    if (-not (Test-Path -LiteralPath (Join-Path $sourceDirectory $file) -PathType Leaf)) {
        throw "Required file is missing: $file. Run the installer from the complete project folder."
    }
}
$logoSource = Join-Path $sourceDirectory "assets\delton-logo.png"

# 1) Stop every running copy so files are not in use
Write-Host "[1/6] Stopping running copies of Track Printer..."
$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($task) { Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue }
foreach ($p in @($Port, 8080)) {
    Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue | ForEach-Object {
        $proc = Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue
        if ($proc -and $proc.ProcessName -like "python*") {
            Write-Host "      stopping $($proc.ProcessName) (PID $($proc.Id)) on port $p"
            Stop-Process -Id $proc.Id -Force
        }
    }
}
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine -like "*run_windows_autostart.ps1*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 2

# 2) Make the old install folder writable again (an old install locked its permissions)
Write-Host "[2/6] Preparing $InstallDirectory ..."
New-Item -ItemType Directory -Force -Path $InstallDirectory | Out-Null
& takeown.exe /F $InstallDirectory /R /D Y | Out-Null
& icacls.exe $InstallDirectory /reset /T /C /Q | Out-Null
& icacls.exe $InstallDirectory /grant "*S-1-5-32-544:(OI)(CI)F" /T /C /Q | Out-Null
Get-ChildItem -LiteralPath $InstallDirectory -Recurse -Force -File -ErrorAction SilentlyContinue |
    ForEach-Object { if ($_.IsReadOnly) { $_.IsReadOnly = $false } }
foreach ($dir in @("assets", "files", "pending")) {
    New-Item -ItemType Directory -Force -Path (Join-Path $InstallDirectory $dir) | Out-Null
}

# 3) Copy program files
Write-Host "[3/6] Copying program files..."
foreach ($file in $applicationFiles) {
    Copy-Item -LiteralPath (Join-Path $sourceDirectory $file) -Destination (Join-Path $InstallDirectory $file) -Force
}
if (Test-Path -LiteralPath $logoSource) {
    Copy-Item -LiteralPath $logoSource -Destination (Join-Path $InstallDirectory "assets\delton-logo.png") -Force
}

# 4) Carry over data: database and lists
Write-Host "[4/6] Copying data (database, people/work/personal lists, printer certificate)..."
foreach ($file in $dataFiles) {
    $src = Join-Path $sourceDirectory $file
    $dst = Join-Path $InstallDirectory $file
    if ((Test-Path -LiteralPath $src) -and -not (Test-Path -LiteralPath $dst)) {
        Copy-Item -LiteralPath $src -Destination $dst -Force
        Write-Host "      copied $file"
    }
}
$srcDb = Join-Path $sourceDirectory "jobs.db"
$dstDb = Join-Path $InstallDirectory "jobs.db"
if (Test-Path -LiteralPath $srcDb) {
    $copyDb = -not (Test-Path -LiteralPath $dstDb)
    if (-not $copyDb) {
        $copyDb = (Get-Item -LiteralPath $srcDb).LastWriteTime -gt (Get-Item -LiteralPath $dstDb).LastWriteTime
        if ($copyDb) {
            $backup = "$dstDb.bak-" + (Get-Date -Format "yyyyMMdd-HHmmss")
            Copy-Item -LiteralPath $dstDb -Destination $backup -Force
            Write-Host "      old installed database backed up to $backup"
        }
    }
    if ($copyDb) {
        Copy-Item -LiteralPath $srcDb -Destination $dstDb -Force
        Write-Host "      copied jobs.db (print/scan history)"
    } else {
        Write-Host "      installed jobs.db is newer - kept it"
    }
}

# 5) Lock down the folder: only SYSTEM, Administrators and the installing user
Write-Host "[5/6] Securing folder permissions..."
$userName = $identity.Name
# Set the folder ACL once, then let every file inherit it (setting (OI)(CI) on files with /T leaves them with no access)
& icacls.exe $InstallDirectory /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" "${userName}:(OI)(CI)M" /C /Q | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Could not set folder permissions on $InstallDirectory" }
& icacls.exe (Join-Path $InstallDirectory "*") /reset /T /C /Q | Out-Null
if (-not (Test-Path -LiteralPath (Join-Path $InstallDirectory "configure_windows_autostart.ps1"))) { throw "Installed files are not readable after setting permissions." }
$null = Get-Content -LiteralPath (Join-Path $InstallDirectory "configure_windows_autostart.ps1") -TotalCount 1

# 6) Register autostart and start it now
Write-Host "[6/6] Registering autostart..."
& (Join-Path $InstallDirectory "configure_windows_autostart.ps1") -InstallDirectory $InstallDirectory -Port $Port

# Desktop shortcut to the dashboard
$shortcut = Join-Path ([Environment]::GetFolderPath("CommonDesktopDirectory")) "Track Printer.url"
Set-Content -LiteralPath $shortcut -Value "[InternetShortcut]`r`nURL=http://127.0.0.1:$Port/`r`n" -Encoding ASCII

Write-Host ""
Write-Host "Done. Track Printer is installed in $InstallDirectory"
Write-Host "It starts automatically when Windows boots (no sign-in needed)."
Write-Host "Dashboard : http://127.0.0.1:$Port   (shortcut 'Track Printer' on the desktop)"
Write-Host "Log file  : $(Join-Path $InstallDirectory 'hp-poller.log')"
Write-Host "Sign in once on the dashboard with 'remember password' ticked; after that it reconnects by itself after every restart."
Stop-Transcript | Out-Null
Start-Sleep -Seconds 8
