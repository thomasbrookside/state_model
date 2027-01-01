@echo off
setlocal

rem Run each pipeline from its own directory; stop immediately on failure.
set "ROOT_DIR=%~dp0"

echo [1/8] Building EPA ECHO Facilities and existing location partitions...
pushd "%ROOT_DIR%data-pipeline\EPA ECHO Facilities"
if errorlevel 1 goto :fail
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [2/8] Building ECHO Effluent Violations measure...
pushd "%ROOT_DIR%data-pipeline\ECHO Effluent Violations"
if errorlevel 1 goto :fail
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [3/8] Building ICIS Air Violations measures...
pushd "%ROOT_DIR%data-pipeline\ICIS Air Violations"
if errorlevel 1 goto :fail
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [4/8] Building RSEI Weighted Facilities measure...
pushd "%ROOT_DIR%data-pipeline\RSEI Weighted Facilities"
if errorlevel 1 goto :fail
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [5/8] Building Census ACS 5-year measures...
pushd "%ROOT_DIR%data-pipeline\Census"
if errorlevel 1 goto :fail
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [6/8] Building Farm Service Agency measures...
pushd "%ROOT_DIR%data-pipeline\Farm Service Agency"
if errorlevel 1 goto :fail
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [7/8] Building Forest Service acreage measures...
pushd "%ROOT_DIR%data-pipeline\US Forest Service Acreage"
if errorlevel 1 goto :fail
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [8/8] Exporting compact GitHub Pages objects...
python "%ROOT_DIR%build_web_data.py"
if errorlevel 1 goto :fail

echo All data pipelines and web data export completed successfully.
pause
exit /b 0

:fail_popd
popd
:fail
echo Pipeline failed. See the error above.
pause
exit /b 1
