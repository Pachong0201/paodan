"""统一运行路径解析：区分只读程序资源目录与可写用户数据目录。

- 开发/测试模式（非 frozen 且未设置 PAODAN_DATA_HOME）：
  bundle_root() 与 user_data_root() 均返回仓库根目录，行为与既有逻辑 100% 一致。
- 打包桌面模式（PyInstaller frozen=True）：
  bundle_root() 指向打包资源目录（只读），user_data_root() 指向用户可写目录
  （Windows 下为 %LOCALAPPDATA%\\PaodanWorkbench，其他平台为 ~/.paodan_workbench）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path


APP_DATA_DIR_NAME = "PaodanWorkbench"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def bundle_root() -> Path:
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def user_data_root() -> Path:
    override = os.getenv("PAODAN_DATA_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if is_frozen():
        local_app_data = os.getenv("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data) / APP_DATA_DIR_NAME
        return Path.home() / ".paodan_workbench"
    return bundle_root()


def bundled_known_cases_path() -> Path:
    return bundle_root() / "data" / "known_cases.jsonl"
