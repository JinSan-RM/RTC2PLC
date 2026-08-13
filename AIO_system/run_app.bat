@echo off
setlocal
set "APP_ROOT=%~dp0"
"%APP_ROOT%env\Scripts\python.exe" "%APP_ROOT%app.py"
endlocal
