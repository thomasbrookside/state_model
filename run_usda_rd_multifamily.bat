@echo off
setlocal
set "ROOT_DIR=%~dp0"
python "%ROOT_DIR%data-pipeline\USDA Rural Development Multifamily\pipeline.py"
if errorlevel 1 goto :fail
python "%ROOT_DIR%build_web_data.py"
if errorlevel 1 goto :fail
echo USDA Rural Development Multifamily measures and web data export completed.
echo Press any key to close this window.
pause >nul
exit /b 0

:fail
echo USDA Rural Development Multifamily pipeline failed. See the error above.
echo Press any key to close this window.
pause >nul
exit /b 1
