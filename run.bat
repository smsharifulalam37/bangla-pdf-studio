@echo off
setlocal EnableDelayedExpansion
set "APP_DIR=%~dp0"
if not exist "%APP_DIR%.venv\Scripts\pythonw.exe" (
    echo [BanglaPDF Studio] Virtual environment not found!
    echo Run: python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
    pause
    exit /b 1
)
set "ARGS="
for %%A in (%*) do (
    set "ARGS=!ARGS! "%%~fA""
)
start "" /D "%APP_DIR%" "%APP_DIR%.venv\Scripts\pythonw.exe" "%APP_DIR%main.py" !ARGS!
