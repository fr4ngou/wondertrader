@echo off
call "%~dp0setup.cmd"
if errorlevel 1 exit /b %errorlevel%
call "%~dp0build.cmd"
if errorlevel 1 exit /b %errorlevel%
echo Next: scripts\start-qmt-proxy.cmd
echo After pairing and starting the QMT Agent: scripts\start-guanheng.cmd
