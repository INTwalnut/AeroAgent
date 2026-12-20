@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
if not exist ".venv\Scripts\python.exe" (
    echo Missing Python environment. Run uv sync --frozen first.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m scripts.start_windows %*
if errorlevel 1 pause
