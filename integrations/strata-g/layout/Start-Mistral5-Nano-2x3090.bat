@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "NANO_HOME=G:\strata02\Strata-G\Mistral5-Nano-sm86"
set "NANO_PY=G:\strata\Strata-0.2.13\.venv\Scripts\python.exe"
set "PATH=C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.9\bin;%PATH%"
if not exist "%NANO_HOME%\run_nano.py" (
  echo Cannot find the Nano runtime on drive G.
  pause
  exit /b 1
)
if not exist "%NANO_PY%" (
  echo Cannot find Strata Python on G.
  pause
  exit /b 1
)
"%NANO_PY%" -I -B -X utf8 -u "%NANO_HOME%\run_nano.py" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" if "%~1"=="" pause
exit /b %RC%
