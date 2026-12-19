[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$PrinterName,
    [string]$AppUrl = "http://127.0.0.1:8080"
)

$ErrorActionPreference = "Stop"
$spoolDirectory = Join-Path $env:windir "System32\spool\PRINTERS"
$statePath = Join-Path $PSScriptRoot "captured-jobs.json"
$logPath = Join-Path $PSScriptRoot "spool-capture.log"
$stableFiles = @{}
$capturedJobs = @{}

function Write-Log([string]$Message) {
    Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format s) $Message"
}

function Get-JobProperty($Job, [string[]]$Names, $Default = "") {
    foreach ($name in $Names) {
        $property = $Job.PSObject.Properties[$name]
        if ($property -and $null -ne $property.Value -and "$($property.Value)" -ne "") {
            return $property.Value
        }
    }
    return $Default
}

if (Test-Path -LiteralPath $statePath) {
    try {
        $saved = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
        foreach ($property in $saved.PSObject.Properties) {
            $capturedJobs[$property.Name] = $property.Value
        }
    } catch {
        Write-Log "Could not read capture state; continuing with an empty state: $_"
    }
}

Write-Log "Spool watcher started for '$PrinterName'."
while ($true) {
    try {
        $jobs = @(Get-PrintJob -PrinterName $PrinterName -ErrorAction Stop)
        foreach ($job in $jobs) {
            $jobId = [int](Get-JobProperty -Job $job -Names @("ID", "JobId") -Default 0)
            if ($jobId -le 0) { continue }

            $jobName = [string](Get-JobProperty -Job $job -Names @("DocumentName", "JobName") -Default "Printed job")
            $userName = [string](Get-JobProperty -Job $job -Names @("UserName", "Owner") -Default "Unknown user")
            $submitted = Get-JobProperty -Job $job -Names @("SubmittedTime", "SubmitTime") -Default (Get-Date)
            $clientName = [string](Get-JobProperty -Job $job -Names @("ComputerName") -Default $env:COMPUTERNAME)
            $status = [string](Get-JobProperty -Job $job -Names @("JobStatus") -Default "")
            if ($status -notmatch "Printed|Complete") { continue }

            $key = "$jobId|$submitted|$jobName"
            if ($capturedJobs.ContainsKey($key)) { continue }

            $spoolFile = Join-Path $spoolDirectory ("{0:D5}.SPL" -f $jobId)
            if (-not (Test-Path -LiteralPath $spoolFile)) { continue }
            $length = (Get-Item -LiteralPath $spoolFile).Length
            if ($stableFiles.ContainsKey($key) -and $stableFiles[$key] -eq $length) {
                $stableFiles.Remove($key)
            } else {
                $stableFiles[$key] = $length
                continue
            }

            $timestamp = ([datetime]$submitted).ToString("yyyy-MM-ddTHH:mm:ss")
            $query = [ordered]@{
                at = $timestamp
                pc = $clientName
                user = $userName
                doc = "$jobName.spl"
                format = "spl"
            }
            $encodedQuery = ($query.GetEnumerator() | ForEach-Object {
                "{0}={1}" -f [Uri]::EscapeDataString([string]$_.Key), [Uri]::EscapeDataString([string]$_.Value)
            }) -join "&"
            $uri = "$($AppUrl.TrimEnd('/'))/capture?$encodedQuery"
            try {
                Invoke-WebRequest -Uri $uri -Method Post -InFile $spoolFile `
                    -ContentType "application/octet-stream" -TimeoutSec 120 -UseBasicParsing | Out-Null
                $capturedJobs[$key] = (Get-Date).ToString("o")
                $capturedJobs | ConvertTo-Json | Set-Content -LiteralPath "$statePath.tmp" -Encoding UTF8
                Move-Item -LiteralPath "$statePath.tmp" -Destination $statePath -Force
                Write-Log "Captured job $jobId ('$jobName') for $userName."
            } catch {
                Write-Log "Capture failed for job $jobId; it will be retried: $_"
            }
        }
    } catch {
        Write-Log "Queue query failed; retrying: $_"
    }
    Start-Sleep -Seconds 2
}
