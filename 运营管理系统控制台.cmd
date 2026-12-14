@echo Windows launcher retired. See README.md for Mac commands.
@exit /b 2
@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -STA -File "%~dp0tools\operations-system-control.ps1"
