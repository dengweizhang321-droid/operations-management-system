@echo Windows launcher retired. See README.md for Mac commands.
@exit /b 2
@echo off
cd /d "%~dp0"
call npm run preview:isolated
pause
