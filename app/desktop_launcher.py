"""Paodan 报社爆料筛选操作台 — 原生桌面启动器（PyInstaller 窗口模式入口）。

特点：
- 无控制台黑框崩溃防护（stdout/stderr 为 None 时自动重定向到日志）；
- 单实例检测与复用（重复双击桌面图标直接唤起已打开的浏览器页）；
- 嵌入式本地 Uvicorn 服务线程（log_config=None, access_log=False）；
- 轻量暖白纸墨风格 Tkinter 控制窗（打开操作台 / 打开数据目录 / 安全退出）；
- 支持 --selfcheck 端到端自检（供 Windows CI 打包后直接验证 .exe）。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from app.paths import bundle_root, user_data_root

logger = logging.getLogger("app.desktop_launcher")

SELFCHECK_ROUTES = (
    "/",
    "/import",
    "/jobs",
    "/leads",
    "/disclosure",
    "/export",
    "/settings",
)


def _configure_streams(log_dir: Path) -> None:
    """PyInstaller console=False 下 sys.stdout/sys.stderr 为 None，重定向到日志文件。"""
    log_dir.mkdir(parents=True, exist_ok=True)
    if sys.stdout is None or sys.stderr is None:
        log_path = log_dir / "desktop_launcher.log"
        stream = open(log_path, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_dir / "desktop_launcher.log", encoding="utf-8")],
    )


def runtime_instance_file(data_root: Optional[Path] = None) -> Path:
    base = Path(data_root) if data_root else user_data_root()
    return base / "runtime_instance.json"


def _is_loopback_http_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or "").strip())
        return parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and bool(parsed.port)
    except Exception:
        return False


def _probe_stats(url: str, timeout: float = 1.0) -> bool:
    if not _is_loopback_http_url(url):
        return False
    req = urllib.request.Request(f"{url.rstrip('/')}/api/stats", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def find_running_instance(data_root: Optional[Path] = None, timeout: float = 1.0) -> Optional[dict]:
    """检测本机是否已有存活实例；若发现陈旧记录文件则自动清理。"""
    path = runtime_instance_file(data_root)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    url = str(data.get("url") or "").strip() if isinstance(data, dict) else ""
    if _probe_stats(url, timeout=timeout):
        return data
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    return None


def _write_instance_file(data_root: Path, url: str, port: int) -> Path:
    data_root.mkdir(parents=True, exist_ok=True)
    path = runtime_instance_file(data_root)
    payload = {
        "pid": os.getpid(),
        "url": url,
        "port": port,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _remove_instance_file(data_root: Path) -> None:
    try:
        runtime_instance_file(data_root).unlink(missing_ok=True)
    except OSError:
        pass


def _find_free_port(start: int = 8765, max_tries: int = 100) -> int:
    for port in range(start, start + max_tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("未找到可用的本地端口")


def _open_data_folder(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform.startswith("win") and hasattr(os, "startfile"):
            os.startfile(str(folder))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(folder)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(["xdg-open", str(folder)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        logger.warning("打开数据目录失败: %s", exc)


class EmbeddedWorkbenchServer:
    """在后台线程中运行 FastAPI/Uvicorn 本地工作台，不依赖控制台或信号处理。"""

    def __init__(
        self,
        db_path: Path,
        host: str = "127.0.0.1",
        port: int = 8765,
        staging_root: Optional[Path] = None,
    ):
        self.db_path = Path(db_path)
        self.host = host
        self.port = int(port)
        self.staging_root = Path(staging_root) if staging_root else (user_data_root() / "data" / "import_staging")
        self.url = f"http://{self.host}:{self.port}"
        self._server = None
        self._thread: Optional[threading.Thread] = None
        self._error: Optional[BaseException] = None

    def start(self) -> None:
        import uvicorn
        from app.dashboard.server import create_app
        from app.storage.database import Database

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.staging_root.mkdir(parents=True, exist_ok=True)
        Database(self.db_path).close()

        app = create_app(db_path=self.db_path, import_staging_root=self.staging_root)
        config = uvicorn.Config(
            app,
            host=self.host,
            port=self.port,
            log_config=None,
            access_log=False,
        )
        server = uvicorn.Server(config)
        # 子线程中禁用 signal handler 安装，避免 ValueError / 窗口模式异常。
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._server = server

        def _run() -> None:
            try:
                server.run()
            except BaseException as exc:  # noqa: BLE001
                self._error = exc
                logger.exception("嵌入式本地服务异常退出")

        self._thread = threading.Thread(target=_run, name="paodan-desktop-server", daemon=True)
        self._thread.start()

    def wait_ready(self, timeout: float = 15.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._error is not None:
                raise RuntimeError(f"本地服务启动失败: {self._error}") from self._error
            if _probe_stats(self.url, timeout=0.6):
                return True
            if self._thread is not None and not self._thread.is_alive():
                raise RuntimeError("本地服务线程提前退出")
            time.sleep(0.1)
        return False

    def stop(self, timeout: float = 5.0) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)


def _show_error_dialog(message: str) -> None:
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("报社爆料筛选操作台 — 启动异常", message)
        root.destroy()
    except Exception:
        print(f"[ERROR] {message}", file=sys.stderr)


def run_selfcheck() -> int:
    """在临时目录中启动真实本地服务并校验核心依赖与 7 个工作流页面。"""
    from zoneinfo import ZoneInfo

    import opencc

    from app.config import NEWS_SIGNAL_DIR
    from app.governance.config_loader import GovernanceConfig
    from app.rules.config_loader import RuleConfig

    # 验证打包后最容易缺失的数据文件依赖
    cc = opencc.OpenCC("t2s")
    if cc.convert("臺北") != "台北":
        print("DESKTOP_SELFCHECK FAIL: opencc conversion mismatch", file=sys.stderr)
        return 1
    _ = ZoneInfo("Asia/Shanghai")
    RuleConfig(NEWS_SIGNAL_DIR).load_all()
    GovernanceConfig(NEWS_SIGNAL_DIR).load_all()

    tmp_dir = Path(tempfile.mkdtemp(prefix="paodan_selfcheck_"))
    server: Optional[EmbeddedWorkbenchServer] = None
    try:
        db_path = tmp_dir / "selfcheck.db"
        staging = tmp_dir / "staging"
        port = _find_free_port(18765, max_tries=100)
        server = EmbeddedWorkbenchServer(db_path=db_path, host="127.0.0.1", port=port, staging_root=staging)
        server.start()
        if not server.wait_ready(timeout=15.0):
            print("DESKTOP_SELFCHECK FAIL: server did not become ready", file=sys.stderr)
            return 1

        for route in SELFCHECK_ROUTES:
            url = f"{server.url}{route}"
            with urllib.request.urlopen(url, timeout=5.0) as resp:
                if resp.status != 200:
                    print(f"DESKTOP_SELFCHECK FAIL: {route} -> HTTP {resp.status}", file=sys.stderr)
                    return 1
        print("DESKTOP_SELFCHECK: PASS")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"DESKTOP_SELFCHECK FAIL: {exc}", file=sys.stderr)
        return 1
    finally:
        if server is not None:
            server.stop(timeout=5.0)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _run_gui(server: EmbeddedWorkbenchServer, data_root: Path) -> int:
    import tkinter as tk

    win = tk.Tk()
    win.title("报社爆料筛选操作台")
    win.configure(bg="#F6F4EF")
    win.resizable(False, False)

    width, height = 420, 270
    screen_w = win.winfo_screenwidth()
    screen_h = win.winfo_screenheight()
    pos_x = max(0, (screen_w - width) // 2)
    pos_y = max(0, (screen_h - height) // 2)
    win.geometry(f"{width}x{height}+{pos_x}+{pos_y}")

    ico_path = bundle_root() / "assets" / "paodan_workbench.ico"
    if ico_path.exists():
        try:
            win.iconbitmap(default=str(ico_path))
        except Exception:
            pass

    title_lbl = tk.Label(
        win,
        text="报社爆料筛选操作台",
        font=("Microsoft YaHei UI", 15, "bold"),
        bg="#F6F4EF",
        fg="#18181B",
    )
    title_lbl.pack(pady=(22, 4))

    status_lbl = tk.Label(
        win,
        text="● 本地服务运行中（仅限本机访问）",
        font=("Microsoft YaHei UI", 10),
        bg="#F6F4EF",
        fg="#0F766E",
    )
    status_lbl.pack(pady=(0, 12))

    info_frame = tk.Frame(win, bg="#FFFFFF", highlightbackground="#E6E1D8", highlightthickness=1)
    info_frame.pack(fill="x", padx=24, pady=(0, 16))

    tk.Label(
        info_frame,
        text=f"访问地址：{server.url}",
        font=("Microsoft YaHei UI", 9),
        bg="#FFFFFF",
        fg="#18181B",
        anchor="w",
    ).pack(fill="x", padx=12, pady=(8, 2))

    tk.Label(
        info_frame,
        text=f"数据目录：{data_root / 'data'}",
        font=("Microsoft YaHei UI", 8),
        bg="#FFFFFF",
        fg="#6B6863",
        anchor="w",
    ).pack(fill="x", padx=12, pady=(0, 8))

    btn_frame = tk.Frame(win, bg="#F6F4EF")
    btn_frame.pack(fill="x", padx=24)

    def on_open() -> None:
        webbrowser.open(server.url)

    def on_open_data() -> None:
        _open_data_folder(data_root / "data")

    closing = {"done": False}

    def on_quit() -> None:
        if closing["done"]:
            return
        closing["done"] = True
        status_lbl.config(text="正在安全停止本地服务…", fg="#B45309")
        win.update_idletasks()
        server.stop(timeout=5.0)
        _remove_instance_file(data_root)
        win.destroy()

    open_btn = tk.Button(
        btn_frame,
        text="打开操作台",
        command=on_open,
        bg="#9F1239",
        fg="#FFFFFF",
        activebackground="#881337",
        activeforeground="#FFFFFF",
        relief="flat",
        font=("Microsoft YaHei UI", 10, "bold"),
        padx=16,
        pady=7,
        cursor="hand2",
    )
    open_btn.pack(side="left", expand=True, fill="x", padx=(0, 6))

    data_btn = tk.Button(
        btn_frame,
        text="打开数据目录",
        command=on_open_data,
        bg="#FFFFFF",
        fg="#18181B",
        relief="solid",
        bd=1,
        font=("Microsoft YaHei UI", 9),
        padx=10,
        pady=7,
        cursor="hand2",
    )
    data_btn.pack(side="left", padx=(0, 6))

    quit_btn = tk.Button(
        btn_frame,
        text="安全退出",
        command=on_quit,
        bg="#FFFFFF",
        fg="#B91C1C",
        relief="solid",
        bd=1,
        font=("Microsoft YaHei UI", 9),
        padx=10,
        pady=7,
        cursor="hand2",
    )
    quit_btn.pack(side="left")

    tk.Label(
        win,
        text="提示：关闭此窗口即停止本地服务；历史数据会自动保留。",
        font=("Microsoft YaHei UI", 8),
        bg="#F6F4EF",
        fg="#6B6863",
    ).pack(side="bottom", pady=(0, 12))

    win.protocol("WM_DELETE_WINDOW", on_quit)
    win.after(200, on_open)
    win.mainloop()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="paodan-desktop")
    parser.add_argument("--selfcheck", action="store_true", help="运行打包与路由端到端自检")
    parser.add_argument("--headless", action="store_true", help="无图形窗口模式启动")
    args = parser.parse_args(argv)

    data_root = user_data_root()
    log_dir = data_root / "logs"
    _configure_streams(log_dir)

    if args.selfcheck:
        return run_selfcheck()

    existing = find_running_instance(data_root)
    if existing is not None:
        url = str(existing.get("url") or "")
        if url:
            webbrowser.open(url)
        return 0

    from app.config import DB_PATH
    from app.dashboard.config import load_dashboard_config

    server: Optional[EmbeddedWorkbenchServer] = None
    try:
        cfg = load_dashboard_config()
        port = _find_free_port(cfg.port)
        server = EmbeddedWorkbenchServer(
            db_path=Path(DB_PATH),
            host="127.0.0.1",
            port=port,
            staging_root=data_root / "data" / "import_staging",
        )
        server.start()
        if not server.wait_ready(timeout=20.0):
            raise RuntimeError("本地服务在 20 秒内未就绪，请检查日志文件。")
        _write_instance_file(data_root, server.url, port)

        if args.headless:
            print(f"报社爆料筛选操作台已启动：{server.url}")
            try:
                while True:
                    time.sleep(1.0)
            except KeyboardInterrupt:
                return 0
        return _run_gui(server, data_root)
    except Exception as exc:  # noqa: BLE001
        logger.exception("桌面启动器运行失败")
        _show_error_dialog(f"无法启动操作台：\n{exc}\n\n详情请查看：{log_dir / 'desktop_launcher.log'}")
        return 1
    finally:
        if server is not None:
            server.stop(timeout=5.0)
        _remove_instance_file(data_root)


if __name__ == "__main__":
    raise SystemExit(main())
