@echo off
setlocal
if defined GUANHENG_PYTHON goto configured
python -I -B "%~dp0launch.py" strategy %*
exit /b %errorlevel%
:configured
"%GUANHENG_PYTHON%" -I -B "%~dp0launch.py" strategy %*
exit /b %errorlevel%
