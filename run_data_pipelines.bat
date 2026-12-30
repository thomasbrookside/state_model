@echo off
setlocal

rem Run each pipeline from its own directory; stop immediately on failure.
set "ROOT_DIR=%~dp0"

echo [1/5] Building EPA ECHO Facilities and existing location partitions...
pushd "%ROOT_DIR%data-pipeline\EPA ECHO Facilities"
if errorlevel 1 goto :fail
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [2/5] Building ECHO Effluent Violations measure...
pushd "%ROOT_DIR%data-pipeline\ECHO Effluent Violations"
if errorlevel 1 goto :fail
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [3/5] Building ICIS Air Violations measures...
pushd "%ROOT_DIR%data-pipeline\ICIS Air Violations"
if errorlevel 1 goto :fail
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [4/5] Building RSEI Weighted Facilities measure...
pushd "%ROOT_DIR%data-pipeline\RSEI Weighted Facilities"
if errorlevel 1 goto :fail
python pipeline.py %*
if errorlevel 1 goto :fail_popd
popd

echo [5/5] Exporting compact GitHub Pages objects...
python "%ROOT_DIR%build_web_data.py"
if errorlevel 1 goto :fail

echo All data pipelines and web data export completed successfully.
exit /b 0

:fail_popd
popd
:fail
echo Pipeline failed. See the error above.
exit /b 1
