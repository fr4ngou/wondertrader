@echo off
setlocal
set "python=%~dp0..\build\wtpy\Scripts\python.exe"
if not exist "%python%" (
    echo Run scripts\setup.cmd and scripts\build.cmd first. 1>&2
    exit /b 1
)
"%python%" -I -B "%~dp0..\tests\integration\qmt_cpp_adapters\windows_mock.py"
exit /b %errorlevel%
