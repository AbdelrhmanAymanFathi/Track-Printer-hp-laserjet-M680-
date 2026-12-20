@echo off
setlocal

set "INSTALL_SCRIPT=%~dp0install_windows_autostart.ps1"
if not exist "%INSTALL_SCRIPT%" (
    echo Could not find install_windows_autostart.ps1.
    echo Extract the complete project folder before running this file.
    pause
    exit /b 1
)

powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%INSTALL_SCRIPT%"
set "INSTALL_EXIT_CODE=%ERRORLEVEL%"

if "%INSTALL_EXIT_CODE%"=="0" (
    echo.
    echo Setup finished. Track Printer will start automatically when Windows boots.
) else (
    echo.
    echo Setup failed with exit code %INSTALL_EXIT_CODE%.
)

pause
exit /b %INSTALL_EXIT_CODE%
