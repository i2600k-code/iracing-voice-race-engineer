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
echo Q and A demo - type a question in Japanese and press Enter.
echo Try asking about fuel, tires, pit, or the situation.
echo Type exit to quit.
%PY% qa_demo.py
pause
