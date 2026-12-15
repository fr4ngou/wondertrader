@echo off
setlocal
set "python312=%QMT_MANAGER_PYTHON%"
if defined python312 goto launch
set "python312=%LocalAppData%\Programs\Python\Python312\python.exe"
if exist "%python312%" goto launch
set "python312=%ProgramFiles%\Python312\python.exe"
if exist "%python312%" goto launch
where py.exe >nul 2>nul
if errorlevel 1 goto fallback
py -3.12-64 -I -B "%~dp0windows.py" %*
exit /b %errorlevel%
:fallback
set "python312=python.exe"
:launch
"%python312%" -I -B "%~dp0windows.py" %*
exit /b %errorlevel%
