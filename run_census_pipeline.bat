@echo off
setlocal

rem Refresh ACS measures, then rebuild the shared web data from all local outputs.
set "ROOT_DIR=%~dp0"

echo [1/2] Building Census ACS 5-year measures...
pushd "%ROOT_DIR%data-pipeline\Census"
if errorlevel 1 goto :fail
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [2/2] Exporting compact GitHub Pages objects...
python "%ROOT_DIR%build_web_data.py"
if errorlevel 1 goto :fail

echo Census pipeline and web data export completed successfully.
pause
exit /b 0

:fail_popd
popd
:fail
echo Census pipeline failed. See the error above.
pause
exit /b 1
