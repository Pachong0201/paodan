@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo 正在创建「报社爆料筛选操作台」桌面图标...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\create_workbench_shortcut.ps1"
if errorlevel 1 (
    echo.
    echo [ERROR] 创建失败。请确认系统允许运行 PowerShell 脚本，或将错误信息反馈给技术支持。
    pause
    exit /b 1
)
echo.
echo 完成！以后直接双击桌面上的「报社爆料筛选操作台」图标即可进入。
pause
