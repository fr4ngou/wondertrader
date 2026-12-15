@echo off
setlocal
pushd "%~dp0.." || exit /b 1
set "web=%CD%\build\guanheng\.venv\Scripts\python.exe"
set "WTPY_TEST_PYTHON=%CD%\build\wtpy\Scripts\python.exe"
set "uv=%CD%\build\deploy-tools\uv\Scripts\uv.exe"
for %%F in ("%web%" "%WTPY_TEST_PYTHON%" "%uv%") do if not exist "%%~F" (
    echo Run scripts\setup.cmd first. 1>&2
    popd
    exit /b 1
)
set "tests=%CD%\build\web-test-tools"
set "extras="
if /i "%~1"=="--full" set "extras=PyYAML==6.0.3 grpcio-tools==1.71.0 grpcio==1.71.0 protobuf==5.29.6"
"%uv%" pip install --python "%web%" --target "%tests%" --only-binary :all: pytest==8.4.2 %extras%
if errorlevel 1 goto end
set "PYTHONPATH=%CD%\apps\guanheng;%tests%;%CD%\src\QmtAdapters;%CD%\connectors\qmt_shm\host;%CD%\connectors\qmt_shm\agent"
set "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1"
set "PYTEST_ADDOPTS="
set "suite=tests/integration/guanheng/test_wt_run_control.py::test_installed_native_engine_through_web"
if /i "%~1"=="--full" set "suite=tests/integration/guanheng"
"%web%" -B -m pytest -q -rsf --tb=short tests/integration/guanheng_manager/test_web_link.py %suite%
:end
set "rc=%errorlevel%"
popd
exit /b %rc%
