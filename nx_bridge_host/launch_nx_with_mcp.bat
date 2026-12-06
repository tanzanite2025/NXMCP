@echo off
setlocal
set "NX_DIR=%UGII_BASE_DIR%"
if "%NX_DIR%"=="" set "NX_DIR=E:\Program Files\Siemens\NX2312"
set "UGII_BASE_DIR=%NX_DIR%"
if "%UGII_LANG%"=="" set "UGII_LANG=simpl_chinese"
set "UGII_USER_DIR=%~dp0ugii_user_dir"
if "%NXMCP_PORT%"=="" set "NXMCP_PORT=18312"

if not exist "%UGII_BASE_DIR%\NXBIN\ugraf.exe" (
    echo [CRITICAL] ugraf.exe not found under "%UGII_BASE_DIR%\NXBIN\ugraf.exe"
    pause
    exit /b 1
)

start "" "%UGII_BASE_DIR%\NXBIN\ugraf.exe" %*
