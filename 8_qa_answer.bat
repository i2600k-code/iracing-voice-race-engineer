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
%PY% -m pip install SpeechRecognition
%PY% -m pip install keyboard
%PY% -m pip install sounddevice
echo.
echo Starting Race Engineer - Q and A answer edition - v3
echo Hold F9 and speak to ask a question, for example about fuel or tires.
echo If the microphone does not work, type the question in this window instead.
echo Voice uses Windows native speech.
echo Start iRacing and join a session, then wait.
echo Press Ctrl+C to stop.
%PY% main.py --qa --qa-backend speech --speech powershell
pause
