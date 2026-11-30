@echo off
setlocal
cd /d "%~dp0"

if exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" "%~dp0.venv\Scripts\pythonw.exe" -m devtools.lab_launcher
    exit /b 0
)

if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -m devtools.lab_launcher
    exit /b %errorlevel%
)

where pythonw.exe >nul 2>nul
if not errorlevel 1 (
    for /f "delims=" %%P in ('where pythonw.exe') do (
        start "" "%%P" -m devtools.lab_launcher
        goto :eof
    )
)

py -3 -m devtools.lab_launcher
