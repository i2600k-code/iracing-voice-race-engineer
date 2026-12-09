@echo off
cd /d "%~dp0"
set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY where python >nul 2>nul && set PY=python
if not defined PY (
  echo Python was not found on this PC.
  pause
  exit /b 1
)
echo Installing needed parts - first run only, may take a minute.
%PY% -m pip install -r requirements.txt
echo.
echo ===== Audio output devices on this PC =====
%PY% main.py --list-devices
echo.
set /p DEVICE="Type the NUMBER of the device for the engineer voice, or just press Enter for the Windows default: "
echo.
echo Starting Race Engineer with the chosen voice output device - v4.2
echo Voice uses Windows native speech. Questions can be typed in this window.
echo Start iRacing and join a session, then wait.
echo Press Ctrl+C to stop.
if "%DEVICE%"=="" (
  %PY% main.py --qa --qa-backend console --speech powershell
) else (
  %PY% main.py --qa --qa-backend console --speech powershell --speech-device %DEVICE%
)
pause
