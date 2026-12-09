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
%PY% -m pip install vosk
echo.
if not exist "vosk-model-ja" (
  echo NOTE: offline model folder "vosk-model-ja" was not found.
  echo Download vosk-model-small-ja-0.22.zip from https://alphacephei.com/vosk/models
  echo Unzip it, rename the folder to vosk-model-ja, and put it next to this file.
  echo Until then, questions use online recognition or typing automatically.
  echo.
)
echo Starting Race Engineer - OFFLINE Q and A edition - v4
echo Hold F9 and speak to ask a question. Recognition works offline with Vosk.
echo Voice uses Windows native speech.
echo Start iRacing and join a session, then wait.
echo Press Ctrl+C to stop.
%PY% main.py --qa --qa-backend speech --qa-recognizer vosk --speech powershell
pause
