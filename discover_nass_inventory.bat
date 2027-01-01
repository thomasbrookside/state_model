@echo off
setlocal

set "ROOT_DIR=%~dp0"
echo Discovering USDA NASS 2022 county inventory items...
pushd "%ROOT_DIR%data-pipeline\USDA 2022 Census of Agriculture"
if errorlevel 1 goto :fail
python discover_quickstats_inventory.py %*
if errorlevel 1 goto :fail_popd
popd
echo Discovery finished. Review data\discovery\inventory_item_catalog.csv.
pause
exit /b 0

:fail_popd
popd
:fail
echo Discovery failed. See the error above.
pause
exit /b 1
