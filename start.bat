@echo off
cd /d "%~dp0"
python "%~dp0server.py"
if errorlevel 1 (
    echo.
    echo Server exited with an error. Press any key to close.
    pause >nul
)
