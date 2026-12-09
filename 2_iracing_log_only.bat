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
echo Installing needed parts - first run only, may take a minute.
%PY% -m pip install -r requirements.txt
echo.
echo Starting Race Engineer in LOG-ONLY mode - no voice yet.
echo Start iRacing and join a session, then wait.
echo Press Ctrl+C to stop.
%PY% main.py --speech console
pause
