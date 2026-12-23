@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "APP_PYTHON=python"
if exist "..\env\Scripts\python.exe" set "APP_PYTHON=..\env\Scripts\python.exe"
if defined VIRTUAL_ENV if exist "%VIRTUAL_ENV%\Scripts\python.exe" set "APP_PYTHON=%VIRTUAL_ENV%\Scripts\python.exe"
if exist "env\Scripts\python.exe" set "APP_PYTHON=env\Scripts\python.exe"
if exist ".venv\Scripts\python.exe" set "APP_PYTHON=.venv\Scripts\python.exe"
"%APP_PYTHON%" "%~dp0app.py"
set "APP_RESULT=%ERRORLEVEL%"
popd
exit /b %APP_RESULT%
