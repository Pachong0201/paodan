@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo ============================================
echo 报社爆料筛选操作台 — Windows 一键安装
echo ============================================
echo.

set "PY_CMD="
where py >nul 2>nul
if not errorlevel 1 (
    set "PY_CMD=py -3"
) else (
    where python >nul 2>nul
    if not errorlevel 1 (
        set "PY_CMD=python"
    )
)

if "%PY_CMD%"=="" (
    echo [ERROR] 未检测到 Python，请先安装 Python 3.11+（安装时勾选 Add Python to PATH）。
    pause
    exit /b 1
)

echo [1/4] 准备项目虚拟环境 .venv ...
if not exist ".venv\Scripts\python.exe" (
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
        echo [ERROR] 创建虚拟环境失败。
        pause
        exit /b 1
    )
)

echo [2/4] 安装运行依赖 ...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt -c constraints.txt
if errorlevel 1 (
    echo [ERROR] 依赖安装失败，请检查网络连接或使用离线依赖包。
    pause
    exit /b 1
)

echo [3/4] 初始化本地数据库 ...
".venv\Scripts\python.exe" -c "from pathlib import Path; from app.config import DB_PATH; from app.storage.database import Database; Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True); Database(DB_PATH).close()"
if errorlevel 1 (
    echo [ERROR] 数据库初始化失败。
    pause
    exit /b 1
)

echo [4/4] 创建桌面快捷方式 ...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\create_workbench_shortcut.ps1"
if errorlevel 1 (
    echo [WARN] 自动创建桌面图标失败，稍后可手动双击 create_workbench_shortcut.bat 重试。
)

echo.
echo ============================================
echo [OK] 安装完成！
echo 以后直接双击桌面上的「报社爆料筛选操作台」图标即可进入。
echo ============================================
pause
