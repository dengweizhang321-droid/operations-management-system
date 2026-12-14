@echo Windows launcher retired. See README.md for Mac commands.
@exit /b 2
@powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\sales-import-runner.ps1" %*
