@echo off
REM Double-click to start the Scuttlebutt Portal. Keep this window open while you use it.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo First run: creating Python environment...
  python -m venv .venv || goto :fail
  ".venv\Scripts\python.exe" -m pip install --upgrade pip
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto :fail
)
".venv\Scripts\python.exe" app.py %*
echo.
echo The portal has stopped. If you saw an error above, copy it and share it.
echo (If it says the port is in use, the portal is already running - open http://127.0.0.1:8000)
pause
goto :eof
:fail
echo.
echo Setup failed. Make sure Python is installed and you are online, then try again.
pause
