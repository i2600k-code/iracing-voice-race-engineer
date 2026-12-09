@echo off
cd /d "%~dp0"
set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY where python >nul 2>nul && set PY=python
if not defined PY (
  echo Python was not found on this PC.
  echo Please install Python first - see the instructions from Umi.
  pause
  exit /b 1
)
echo Starting DEMO - a simulated race will run for about 4 minutes.
echo Press Ctrl+C to stop.
%PY% main.py --mock
echo.
echo Demo finished.
pause
