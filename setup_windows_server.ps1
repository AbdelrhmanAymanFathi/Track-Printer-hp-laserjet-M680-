#requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$PrinterAddress,
    [string]$PrinterName = "Delton-M680",
    [string]$ShareName = "Delton-M680",
    [string]$DriverName = "HP Universal Printing PCL 6",
    [string]$DriverInf,
    [string]$InstallDirectory = "$env:ProgramData\TrackPrinter"
)

$ErrorActionPreference = "Stop"

$os = Get-CimInstance Win32_OperatingSystem
if ($os.ProductType -eq 1) {
    throw "Run this script on Windows Server, not a Windows client."
}
$parsedAddress = $null
if (-not [System.Net.IPAddress]::TryParse($PrinterAddress, [ref]$parsedAddress)) {
    throw "PrinterAddress must be a valid IP address."
}
if ($PrinterName -notmatch '^[A-Za-z0-9_.-]+$' -or $ShareName -notmatch '^[A-Za-z0-9_.-]+$') {
    throw "Printer and share names may contain only letters, digits, dot, underscore, and hyphen."
}

$python = Get-Command py.exe, python.exe -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $python) {
    throw "Python 3 is required. Install Python 3 from python.org, then rerun this script."
}

Write-Host "Installing Windows Print Server role..."
Install-WindowsFeature Print-Server -IncludeManagementTools | Out-Host

if ($DriverInf -and -not (Get-PrinterDriver -Name $DriverName -ErrorAction SilentlyContinue)) {
    if (-not (Test-Path -LiteralPath $DriverInf)) {
        throw "Printer driver INF not found: $DriverInf"
    }
    & pnputil.exe /add-driver $DriverInf /install
    if ($LASTEXITCODE -ne 0) {
        throw "Windows could not install the printer driver INF."
    }
    Add-PrinterDriver -Name $DriverName -InfPath $DriverInf
}

$driver = Get-PrinterDriver -Name $DriverName -ErrorAction SilentlyContinue
if (-not $driver) {
    $available = (Get-PrinterDriver | Select-Object -ExpandProperty Name) -join "`n  "
    throw "Printer driver '$DriverName' is not installed. Install the HP driver first or pass -DriverInf and the exact -DriverName. Installed drivers:`n  $available"
}

$portName = "TCP_$PrinterAddress"
if (-not (Get-PrinterPort -Name $portName -ErrorAction SilentlyContinue)) {
    Add-PrinterPort -Name $portName -PrinterHostAddress $PrinterAddress -PortNumber 9100
}

$printer = Get-Printer -Name $PrinterName -ErrorAction SilentlyContinue
if ($printer) {
    Set-Printer -Name $PrinterName -DriverName $DriverName -PortName $portName `
        -Shared $true -ShareName $ShareName -KeepPrintedJobs $true
} else {
    Add-Printer -Name $PrinterName -DriverName $DriverName -PortName $portName `
        -Shared $true -ShareName $ShareName -KeepPrintedJobs $true
}

$spooler = Get-Service Spooler
if ($spooler.Status -ne "Running") {
    Start-Service Spooler
}
Set-Service Spooler -StartupType Automatic

$firewallRules = Get-NetFirewallRule -Direction Inbound -ErrorAction SilentlyContinue |
    Where-Object {
        $_.Name -match '^(FPS-SMB-In-TCP|FPSSVC-In-TCP)$' -or
        $_.DisplayGroup -match 'File and Printer Sharing|Print Spooler'
    }
if ($firewallRules) {
    $firewallRules | Set-NetFirewallRule -Enabled True -Profile Domain,Private
} else {
    $rule = Get-NetFirewallRule -Name "TrackPrinter-SMB-In" -ErrorAction SilentlyContinue
    if (-not $rule) {
        New-NetFirewallRule -Name "TrackPrinter-SMB-In" -DisplayName "Track Printer SMB sharing" `
            -Direction Inbound -Action Allow -Protocol TCP -LocalPort 445 -Profile Domain,Private | Out-Null
    }
}

$sourceDirectory = $PSScriptRoot
New-Item -ItemType Directory -Force -Path $InstallDirectory, (Join-Path $InstallDirectory "files") | Out-Null
foreach ($file in @("app.py", "approval_engine.py", "start_windows_server.ps1", "watch_windows_spool.ps1", "configure_windows_autostart.ps1", "run_windows_autostart.ps1", "install_windows_autostart.ps1", "install_windows_autostart.bat", "web.config.example", ".env.example")) {
    $source = Join-Path $sourceDirectory $file
    if (-not (Test-Path -LiteralPath $source)) {
        throw "Required application file is missing: $source"
    }
    Copy-Item -LiteralPath $source -Destination (Join-Path $InstallDirectory $file) -Force
}
$logoSource = Join-Path $sourceDirectory "assets\delton-logo.png"
if (-not (Test-Path -LiteralPath $logoSource)) {
    throw "Company logo is missing: $logoSource"
}
$assetsDirectory = Join-Path $InstallDirectory "assets"
New-Item -ItemType Directory -Force -Path $assetsDirectory | Out-Null
Copy-Item -LiteralPath $logoSource -Destination (Join-Path $assetsDirectory "delton-logo.png") -Force

$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
& icacls.exe $InstallDirectory /inheritance:r /grant:r `
    "SYSTEM:(OI)(CI)F" "BUILTIN\Administrators:(OI)(CI)F" "${identity}:(OI)(CI)M" /T | Out-Host
if ($LASTEXITCODE -ne 0) {
    throw "Could not secure application data folder permissions."
}

$operationalLog = "Microsoft-Windows-PrintService/Operational"
& wevtutil.exe sl $operationalLog /e:true

$watcherPath = Join-Path $InstallDirectory "watch_windows_spool.ps1"
$actionArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$watcherPath`" -PrinterName `"$PrinterName`" -AppUrl `"http://127.0.0.1:8080`""
$action = New-ScheduledTaskAction -Execute "PowerShell.exe" -Argument $actionArgs
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "TrackPrinter-Spool-Capture" -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName "TrackPrinter-Spool-Capture"

Write-Host ""
Write-Host "Windows print share created: \\$env:COMPUTERNAME\$ShareName"
Write-Host "Printer IP: $PrinterAddress (RAW 9100)"
Write-Host "Application files installed in: $InstallDirectory"
Write-Host "Start the dashboard with: $InstallDirectory\start_windows_server.ps1"
