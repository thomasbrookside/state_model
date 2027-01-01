@echo off
setlocal

rem Discover USDA Quick Stats items, build 2022 animal inventory measures, and export web data.
set "ROOT_DIR=%~dp0"

echo [1/3] Discovering USDA 2022 Census county and state inventory records...
pushd "%ROOT_DIR%data-pipeline\USDA 2022 Census of Agriculture"
if errorlevel 1 goto :fail
python discover_quickstats_inventory.py %*
if errorlevel 1 goto :fail_popd

echo [2/3] Building USDA 2022 Census animal inventory measures...
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [3/3] Exporting compact web data...
python "%ROOT_DIR%build_web_data.py"
if errorlevel 1 goto :fail

echo USDA 2022 Census of Agriculture pipeline and web data export completed.
pause
exit /b 0

:fail_popd
popd
:fail
echo USDA 2022 Census of Agriculture pipeline failed. See the error above.
pause
exit /b 1
