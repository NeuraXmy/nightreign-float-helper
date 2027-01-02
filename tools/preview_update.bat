@echo off
cd /d "%~dp0.."
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" -m tools.preview_update
) else (
    uv run python -m tools.preview_update
    if errorlevel 1 pause
)
