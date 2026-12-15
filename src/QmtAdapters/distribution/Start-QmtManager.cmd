@echo off
setlocal
if defined QMT_MANAGER_PYTHON goto explicit
where py.exe >nul 2>nul
if errorlevel 1 goto defaultpython
py -3.12-64 -I -B "%~dp0launch.py" %*
goto done
:defaultpython
python -I -B "%~dp0launch.py" %*
goto done
:explicit
"%QMT_MANAGER_PYTHON%" -I -B "%~dp0launch.py" %*
:done
set "code=%errorlevel%"
if not "%code%"=="0" if "%~1"=="" pause
exit /b %code%
