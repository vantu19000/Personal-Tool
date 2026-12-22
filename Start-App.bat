@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
title Personal-Tool Server
cd /d "%~dp0"

set "VENV_PY=.venv\Scripts\python.exe"
set "HOST=127.0.0.1"
set "PORT=9981"

if exist ".env" (
    for /f "usebackq tokens=1,* delims==" %%a in (".env") do (
        set "k=%%a"
        set "v=%%b"
        if /i "!k!"=="HOST" if not "!v!"=="" set "HOST=!v!"
        if /i "!k!"=="PORT" if not "!v!"=="" set "PORT=!v!"
    )
)

echo ============================================================
echo   Personal-Tool Server
echo ============================================================
echo.

if not exist "%VENV_PY%" (
    echo [ERROR] Khong tim thay Python virtual environment tai: %VENV_PY%
    echo         Vui long tao .venv va cai dat requirements.txt truoc.
    echo.
    pause
    exit /b 1
)

echo [INFO] Checking service on %HOST%:%PORT%...
"%VENV_PY%" -c "import socket, sys; s = socket.socket(); s.settimeout(0.5); err = s.connect_ex(('%HOST%', int('%PORT%'))); s.close(); sys.exit(0 if err == 0 else 1)"
if %errorlevel%==0 (
    echo [OK]   Service is already running on port %PORT% ^(http://%HOST%:%PORT%/^)
    echo [INFO] Opening browser...
    start "" "http://%HOST%:%PORT%/"
    timeout /t 2 /nobreak >nul
    exit /b 0
)

echo [INFO] Service starting on http://%HOST%:%PORT%/ ...
echo [INFO] Press Ctrl+C (or run Stop-App.bat) to stop the server.
echo ------------------------------------------------------------
echo.

rem Background waiter: open browser once port is ready
start "" /b "%VENV_PY%" start_app.py --open-when-ready

"%VENV_PY%" -m uvicorn main:app --host %HOST% --port %PORT% --reload
set "EXIT_CODE=%errorlevel%"

echo.
echo ------------------------------------------------------------
echo [INFO] Service stopped (exit code: %EXIT_CODE%).
if not "%EXIT_CODE%"=="0" pause
exit /b %EXIT_CODE%
