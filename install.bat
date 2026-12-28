@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel% equ 0 (
  set "PY_CMD=py -3"
) else (
  set "PY_CMD=python"
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment...
  %PY_CMD% -m venv .venv
  if %errorlevel% neq 0 goto :fail
)

echo Upgrading pip and installing dependencies...
".venv\Scripts\python.exe" -m pip install --upgrade pip
if %errorlevel% neq 0 goto :fail

".venv\Scripts\pip.exe" install -r requirements.txt
if %errorlevel% neq 0 goto :fail

if not exist "rules.json" (
  if exist "rules.example.json" (
    copy /y "rules.example.json" "rules.json" >nul
    echo Created rules.json from rules.example.json
  )
)

echo SmartMix install complete.
pause
exit /b 0

:fail
echo Install failed. Check that Python 3.10+ is installed and on PATH.
pause
exit /b 1
