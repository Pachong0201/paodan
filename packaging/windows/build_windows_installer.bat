@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0\..\.."
set "VER=%~1"
if "%VER%"=="" set "VER=5.1.0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_windows_installer.ps1" -Version "%VER%"
if errorlevel 1 (
    echo.
    echo [ERROR] Windows 安装包构建失败。
    pause
    exit /b 1
)
echo.
pause
