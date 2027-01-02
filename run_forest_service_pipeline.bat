@echo off
setlocal

rem Build Forest Service acreage measures and export the shared web data.
set "ROOT_DIR=%~dp0"

echo [1/2] Building Forest Service acreage measures...
pushd "%ROOT_DIR%data-pipeline\US Forest Service Acreage"
if errorlevel 1 goto :fail
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [2/2] Exporting compact web data...
python "%ROOT_DIR%build_web_data.py"
if errorlevel 1 goto :fail

echo Forest Service acreage pipeline and web data export completed.
pause
exit /b 0

:fail_popd
popd
:fail
echo Forest Service acreage pipeline failed. See the error above.
pause
exit /b 1
