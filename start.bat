@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
  echo Virtual environment not found. Running install.bat first...
  call "%~dp0install.bat"
)

if not exist "rules.json" (
  if exist "rules.example.json" (
    copy /y "rules.example.json" "rules.json" >nul
  )
)

start "" ".venv\Scripts\pythonw.exe" "%~dp0app.py"
exit /b 0
