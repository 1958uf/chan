@echo off
setlocal
rem Launcher for the ADL (Advance-Decline Line) indicator CLI tool.
rem Input : none. Default index/mode come from config.json.
rem Output: interactive console UI. Type q to quit.
rem Note : this file must stay ASCII-only; cmd.exe misparses UTF-8
rem        Chinese text in batch files across codepage switches.
rem        All Chinese UI text is printed by adl.py instead.
chcp 65001 >nul
title ADL Console

set "APP_DIR=%~dp0"
set "PYTHON=%APP_DIR%\.venv\Scripts\python.exe"

if not exist "%PYTHON%" (
    echo [ERROR] Python venv not found:
    echo %PYTHON%
    echo See README.md ^(Chinese^) to set it up:
    echo   python -m venv .venv
    echo   .venv\Scripts\python -m pip install httpx
    goto :error
)
if not exist "%APP_DIR%\adl.py" (
    echo [ERROR] adl.py not found in %APP_DIR%
    goto :error
)
if not exist "%APP_DIR%\config.json" (
    echo [ERROR] config.json not found in %APP_DIR%
    goto :error
)

pushd "%APP_DIR%"
set "PYTHONIOENCODING=utf-8"

echo ==================================================
echo Starting ADL (Advance-Decline Line) console...
echo First run downloads full-market history data
echo (about 3-5 minutes). Type h for help, q to quit.
echo UI text is Chinese.
echo ==================================================

"%PYTHON%" -X utf8 adl.py
set "EXIT_CODE=%ERRORLEVEL%"
popd

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] Program exited with code %EXIT_CODE%. See log above.
    pause
)
exit /b %EXIT_CODE%

:error
echo.
pause
exit /b 1
