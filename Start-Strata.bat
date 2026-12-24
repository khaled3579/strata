@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "STRATA_PORTABLE_ROOT=%~dp0"
set "PYTHONUTF8=1"
set "PYTHONNOUSERSITE=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONHOME="
set "PYTHONPATH="
set "STRATA_BOOTSTRAP_OFFLINE="
set "STRATA_NONINTERACTIVE="
if not "%~1"=="" set "STRATA_NONINTERACTIVE=1"
set "STRATA_PY=%~dp0.portable\py\Scripts\python.exe"
if exist "%~dp0.portable\py\python.exe" set "STRATA_PY=%~dp0.portable\py\python.exe"
if not exist "%STRATA_PY%" goto setup
"%STRATA_PY%" -I -B -c "import sys;sys.exit(0 if sys.version_info>=(3,10) and sys.maxsize>2**32 else 1)" >nul 2>&1
if not errorlevel 1 goto launch
:setup
if "%~1"=="" goto bootstrap
if /I "%~1"=="--offline" set "STRATA_BOOTSTRAP_OFFLINE=1"
if /I "%~1"=="--stop" set "STRATA_BOOTSTRAP_OFFLINE=1"
shift /1
goto setup
:bootstrap
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%STRATA_PORTABLE_ROOT%tools\portable-python.ps1"
if errorlevel 1 goto fail
set "STRATA_PY=%STRATA_PORTABLE_ROOT%.portable\py\Scripts\python.exe"
:launch
"%STRATA_PY%" -I -B -X utf8 -u "%STRATA_PORTABLE_ROOT%tools\portable.py" %*
if errorlevel 1 goto fail
exit /b 0
:fail
if not defined STRATA_NONINTERACTIVE pause
exit /b 1
