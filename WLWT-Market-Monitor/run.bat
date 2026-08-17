@echo off
REM ============================================================
REM  WLWT Newsroom Tools - launcher
REM  Double-click this file to start the monitor.
REM  (First-time setup is in INSTALL.txt)
REM ============================================================
setlocal
cd /d "%~dp0"
title WLWT Newsroom Tools

REM -- Find a Python launcher: prefer the "py" launcher, then "python" --
set "PYEXE="
where py >nul 2>&1 && set "PYEXE=py"
if not defined PYEXE ( where python >nul 2>&1 && set "PYEXE=python" )

if not defined PYEXE (
  echo.
  echo   Python was not found on this PC.
  echo   1^) Install Python 3 from https://www.python.org/downloads/
  echo   2^) During install, TICK "Add python.exe to PATH"
  echo   3^) Then follow INSTALL.txt, and double-click this file again.
  echo.
  pause
  exit /b 1
)

REM -- Make sure Playwright is installed before we try to run --
%PYEXE% -c "import playwright" >nul 2>&1
if errorlevel 1 (
  echo.
  echo   Playwright is not installed yet. Run these two commands once
  echo   in this folder, then double-click this file again:
  echo.
  echo       %PYEXE% -m pip install playwright
  echo       %PYEXE% -m playwright install chromium
  echo.
  echo   ^(Full step-by-step is in INSTALL.txt^)
  echo.
  pause
  exit /b 1
)

echo.
echo   Starting WLWT Newsroom Tools...
echo   Open on this PC:      http://localhost:8090/   (monitor at /monitor)
echo   From other desks:      http://THIS-PCS-IP:8090/   (IT: allow inbound TCP 8090)
echo.
echo   Leave this window open while it runs. Press Ctrl+C to stop.
echo.
%PYEXE% wlwt_site.py

echo.
echo   Stopped.
pause
endlocal
