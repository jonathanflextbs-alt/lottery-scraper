@echo off
rem Double-click to run the blocked states (AR AZ IL MS). Turn the US VPN ON first.
rem To pick states:  run_local.bat AZ IL
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python launcher "py" not found. Install Python from python.org ^(tick "Add to PATH"^).
  pause
  exit /b 1
)
py run_local.py %*
echo.
pause
