@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe py -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 (
  echo Nie udalo sie zainstalowac bibliotek. Sprawdz instalacje Pythona.
  pause
  exit /b 1
)
.venv\Scripts\python.exe -u app.py %*
if errorlevel 1 exit /b %errorlevel%
pause
