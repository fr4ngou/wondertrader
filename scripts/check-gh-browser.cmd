@echo off
setlocal
pushd "%~dp0.." || exit /b 1
set "web=%CD%\build\guanheng\.venv\Scripts\python.exe"
if not exist "%web%" (
    echo Run scripts\setup.cmd first. 1>&2
    popd
    exit /b 1
)
"%web%" -I -B scripts\project_support\check_guanheng_browser.py
set "rc=%errorlevel%"
popd
exit /b %rc%
