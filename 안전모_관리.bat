@echo off
setlocal
title SafeOn Helmet Monitor
set "LAUNCHER=%~dp0Helmet_Monitor\launcher.ps1"
if not exist "%LAUNCHER%" (
    echo [ERROR] Launcher not found: "%LAUNCHER%"
    echo Keep this BAT file next to the Helmet_Monitor folder.
    if "%~1"=="" pause
    endlocal & exit /b 2
)
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%LAUNCHER%" %*
set "CODE=%ERRORLEVEL%"
endlocal & exit /b %CODE%
