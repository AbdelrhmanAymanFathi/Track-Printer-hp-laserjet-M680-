# Track Printer — Windows Server handoff

This README is the project handoff for the next person or coding assistant working on Track Printer. Read it before changing code or configuring the server.

## Project goal

Use **Windows Server as the only print server** for the HP Color LaserJet MFP M680. The Track Printer dashboard tracks print-log metadata (who printed what and when); it does not collect or provide print documents.

There is no Linux/CUPS print gateway in this design.

## Required network topology

The physical HP printer is connected by Ethernet to the router, and the Windows Server is also connected by Ethernet to that same router. Both must be reachable on the same local network (preferably the same subnet/VLAN). The router is only providing LAN connectivity; Windows Server is the print server.

```text
Windows clients ──LAN──┐
                       ├── Router / LAN switch
Windows Server ──LAN───┤
HP printer ──────LAN───┘
```

Give the printer and Windows Server stable addresses (DHCP reservations are recommended). The server must be able to reach the printer on TCP port 9100, and clients must be able to reach the server's shared printer. If the router has guest Wi-Fi isolation, VLAN separation, or client isolation enabled, allow the required traffic between these devices or place them on the same trusted LAN. Do not configure internet port forwarding for the printer or dashboard.

Before creating the queue, verify from Windows Server:

```powershell
Test-NetConnection -ComputerName "<PRINTER-IP>" -Port 9100
```

The result should show `TcpTestSucceeded : True`. Replace `<PRINTER-IP>` with the printer's current LAN address when running the setup script.

## What is implemented

1. **Print sharing:** `setup_windows_server.ps1` installs the Windows Print Server role, creates a TCP/IP queue to the printer on RAW port 9100, shares it as `Delton-M680`, disables retained spool jobs, and enables applicable Windows printer-sharing firewall rules.
2. **Dashboard:** `app.py` provides an Arabic dashboard with search, file-type/date filters, manual work/personal labels, daily groups, and CSV export. The login page asks for the printer IP and password; Job Log and Color Usage URLs are built from that IP. The password stays in process memory and is not written to disk.
3. **Branding:** `assets/delton-logo.png` is served locally and copied to the Windows installation by the setup script.
4. **Background monitoring:** the dashboard polls while `app.py` is running. Keep the process running for continuous collection; `setup_windows_server.ps1` does not register the Job Log app as a Windows startup task.
5. **Windows launch:** `start_windows_server.ps1` starts the dashboard and displays the local dashboard URL.

## Print-log source

The dashboard records the fields available in the HP Job Log, including the user, job name, status, and print time. It does not retrieve the original document or spool data.

Jobs are grouped by print date. Use the **من** and **إلى** fields to filter an inclusive date range; search, category tabs, and CSV export keep the selected range.

If a print from today is missing, first check whether it appears in the printer's own **Job Log**. The dashboard can only show entries returned by that page. Check the status at the top after signing in. The IP and password are not saved; enter them again after restarting the app.

## Printer Job Log (Information > Job Log)

`app.py` builds the HP Job Log URL `/hp/device/JobLogReport/Edit?jsAnchor=JobLogReportViewSectionId` from the printer IP entered on the login page. The Job Log path itself is fixed internally. Every job has a stable id from the printer, so polling is idempotent. The printer keeps only about 30 recent jobs, so the dashboard must stay running.

- The log records the **account the job arrived under**. For Windows IPP jobs this is the computer account (for example, `DOMAIN\COMPUTER$`), for walk-up jobs it is the local access-code account, otherwise `Guest`. Map computers to people in `people.txt` (`COMPUTER$ = Name`, git-ignored).
- For each job the app requests `/hp/device/JobLogReportDetails/Index?id=<job-id>` directly and extracts the printer's file type, explicit page/sheet counts, and other relevant fields from paired table cells. Jobs without an extracted file type are retried up to three times. It does not infer a paper count when HP does not report one. The first list page is saved as `last_joblog.html`.
- A job time shown without a date is assigned to today, or yesterday if that time is still in the future.
- The app also reads the printer's per-job Color Usage report (`ReportsAndTestsView/Index`). Its `App` column contains the original filename, and its job ID and timestamp are matched to Job Log rows so names replace generic IDs such as `IPP-JOB-0001-01`. The URL can be overridden with `LOG_URL`. The printer's general Usage Page may show totals rather than per-job data and cannot provide per-job filenames.
- The Job Log Details page may supply an exact file type (for example JPEG); otherwise the app falls back to the filename extension, and shows "غير محدد" rather than guessing when neither is available.
- The dashboard's **إعدادات الألوان** page reads the HP Restrict Color setting and can apply Enable Color, Disable Color, or custom color access. Applying this global printer setting requires confirmation and is verified against the printer afterward; the existing custom-access rules are preserved.

## Scan file names (v8)

The HP Job Log names every scan after its Quick Set (for example `Scan Folder`), not the saved file, and its details page has no file name. The app reads the scan destination folder written in each job's details (for example `\\Win-fabq73cs1r5\shared\Scan Folder`) and links each file to the scan job whose completion time is closest to the file's modified time. The file name then appears in the "الملف / المهمة" column, search, and CSV.

- The Windows account running `app.py` must be able to read the scan folder.
- `TRACKPRINTER_SCAN_DIR` overrides the folder (several folders separated by `;`), e.g. a local path when the app runs on the file server.
- `TRACKPRINTER_SCAN_SLACK` (seconds, default 30) allows for clock difference between the printer and the server.
- A watcher thread checks the scan folder every `TRACKPRINTER_SCAN_EVERY` seconds (default 2) and records every new file in the `scan_files` table of `jobs.db` (name, modified time, size). Matching uses that table, so a file that is cut, moved or deleted from the folder keeps its name on the scan job; job details then say the file was moved or deleted and when. An unreachable folder never marks files as deleted.
- If the printer ever reports a `File Name` field in job details, that value is used directly.

Real-time: the printer is polled every `EVERY` seconds (default 5). The dashboard checks `/stamp` every 2 seconds and re-renders only when the data changed.

## Files and responsibilities

| File | Purpose |
|---|---|
| `app.py` | Dashboard, HP job-log polling, and local HTTP endpoints |
| `setup_windows_server.ps1` | Administrator setup for the print queue, sharing, firewall, app files, and background task |
| `start_windows_server.ps1` | Starts the background monitor if it is stopped |
| `run_background.ps1` | Decrypts the local DPAPI configuration and runs the dashboard/log poller under SYSTEM |
| `install_windows_autostart.bat` | One-click Windows installer that registers the dashboard to start at boot |
| `install_windows_autostart.ps1` | Copies the app into ProgramData and configures its startup task |
| `assets/delton-logo.png` | Company logo shown in the dashboard |
| `tests/test_dashboard.py` | Tests dashboard routes, date filtering, daily grouping, CSV export, and logo serving |

The repository intentionally does **not** contain the live database, printer certificate, imported printer pages, or local classification word lists. These files are ignored by Git.

## Windows Server prerequisites

- A supported Windows Server installation on the same LAN as the printer and client computers.
- A stable/reserved IP address for the server and printer; both are wired to the same router/LAN as described above.
- Network access from the server to the printer’s TCP port 9100.
- Python 3 installed for all users so the SYSTEM background task can run it.
- A signed HP printer driver installed on the server. The script’s default driver name is `HP Universal Printing PCL 6`; the exact name must match `Get-PrinterDriver`. The script can also install a driver INF when `-DriverInf` is provided.
- Administrator rights to install the Print Server role, create a shared queue, and configure the firewall.

## Windows Server setup — step by step

### 1. Get the project onto the server

Clone/download this repository on the Windows Server. Do not copy `jobs.db`, `printer.pem`, `last_page.html`, or local word lists from another machine.

### 2. Install the HP driver

Install the signed HP driver package on Windows Server before creating the queue. Check its exact registered name:

```powershell
Get-PrinterDriver | Select-Object -ExpandProperty Name
```

If installing from an INF, use the INF file path (not just its folder) in the setup command below.

### 3. Create and share the queue

Open **Windows PowerShell as Administrator** in the project directory. Replace the example address with the printer’s actual IP, and replace the driver name if Windows registered it differently:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup_windows_server.ps1 `
  -PrinterAddress "192.0.2.10" `
  -PrinterName "Delton-M680" `
  -ShareName "Delton-M680" `
  -DriverName "HP Universal Printing PCL 6"
```

To supply the driver INF:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup_windows_server.ps1 `
  -PrinterAddress "192.0.2.10" `
  -DriverName "EXACT DRIVER NAME FROM Get-PrinterDriver" `
  -DriverInf "C:\Drivers\HP\printer-driver.inf"
```

The script installs the Print Server feature, creates/updates the queue and share, configures the spool watcher, and copies the app to `%ProgramData%\TrackPrinter`. It does not ask for or store the HP password or register the Job Log poller.

### 4. Configure and start background monitoring

Run `start_windows_server.ps1`; it does not ask for printer details in PowerShell. Open the dashboard and enter the printer IP and password on its login page. The app builds its Job Log and Color Usage URLs from that IP. The password stays in memory and must be entered again after restarting the app.

For a one-click install, extract the complete project folder and run `install_windows_autostart.bat`. Approve the Windows UAC prompt; the installer copies the app to `%ProgramData%\TrackPrinter` and registers a Scheduled Task that starts it at boot. Python 3 must already be installed. This installs the dashboard and log poller only; it does not configure printer sharing or install the HP driver.

The startup task stores the default printer URL but never the printer password. After each reboot, open the dashboard and enter the printer IP and password to begin collecting logs; sign in again after any app restart. For an existing installation, `configure_windows_autostart.ps1` can still be run as Administrator to update or recreate the startup task.

The app runs in the foreground and polls only while its process is running. Keep the PowerShell window open for continuous collection. To start it, run:

```powershell
& "$env:ProgramData\TrackPrinter\start_windows_server.ps1"
```

Open the dashboard locally on the server whenever you want to review the saved logs:

```text
http://127.0.0.1:8080
```

The dashboard intentionally binds to loopback and has no login system. Do not expose port 8080 to the LAN or the internet.

### 5. Add the shared printer to Windows clients

On each client, add the shared printer once:

1. Open **Settings → Bluetooth & devices → Printers & scanners → Add device → Add manually**.
2. Choose **Select a shared printer by name**.
3. Enter `\\SERVER-NAME\Delton-M680` (or `\\SERVER-IP\Delton-M680`).
4. Use the signed driver supplied by the print server and print a test page.

Do not use `Win + R` as the printer-install workflow; use the Add Printer wizard. If clients are joined to Active Directory, prefer the server’s domain DNS name. Point and Print policies may require administrator approval to install the server’s driver.

## Verify the installation

Run these commands on Windows Server:

```powershell
Get-Printer -Name "Delton-M680" |
  Format-List Name,DriverName,PortName,Shared,ShareName,KeepPrintedJobs

Get-Service Spooler
Get-PrintJob -PrinterName "Delton-M680"
```

Then print a small test document from a client and verify:

1. It prints successfully through the Windows Server share.
2. `start_windows_server.ps1` is running and the dashboard status shows a successful Job Log poll after connecting.
3. The user, job name, and print time appear in the dashboard if provided by the HP Job Log.

## Troubleshooting

- **Queue creation says the driver is missing:** install the signed HP driver, copy the exact name from `Get-PrinterDriver`, and rerun setup with `-DriverName`. If needed, pass its INF path with `-DriverInf`.
- **Client cannot find/connect to the share:** confirm the client can resolve/reach the server, use `\\SERVER-NAME\Delton-M680` in the Add Printer wizard, and check Windows Firewall/domain Point and Print policy.
- **Job prints but no job appears in the dashboard:** confirm the job appears on the printer's Job Log page, sign in with the printer IP and password, and read the status message at the top. The dashboard only tracks metadata supplied by the printer.
- **Polling stops after closing PowerShell:** restart `start_windows_server.ps1`, reconnect from the dashboard, and keep the process running.

## Development and validation

The Python app uses only the standard library. From a development machine with Python 3:

```bash
python -m unittest discover -s tests -v
python -m py_compile app.py tests/test_dashboard.py
```

PowerShell scripts must be validated on the target Windows Server; a Linux development environment cannot execute the Windows PrintManagement cmdlets or confirm the server’s driver behavior.

## Handoff instructions for Claude

Treat this README as the project requirements and deployment plan. The target is Windows Server only; do not reintroduce Linux/CUPS or spool-file capture. Guide the user one step at a time, ask for command output before proceeding when setup fails, and never request or repeat passwords. The immediate deployment parameters to confirm are the server name/IP, the printer IP, and the exact installed HP driver name.

# Track-Printer-hp-laserjet-M680-
