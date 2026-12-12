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
"%uv%" pip install --python "%web%" --target "%tests%" --only-binary :all: pytest==8.4.2
if errorlevel 1 goto end
set "PYTHONPATH=%CD%\apps\guanheng;%tests%"
set "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1"
set "PYTEST_ADDOPTS="
"%web%" -B -m pytest -q tests/integration/guanheng_manager/test_web_link.py tests/integration/guanheng/test_wt_run_control.py::test_installed_native_engine_through_web
:end
set "rc=%errorlevel%"
popd
exit /b %rc%
