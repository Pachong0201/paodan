# -*- coding: utf-8 -*-
"""桌面启动器、冻结路径隔离与 Windows 安装包工程完整性测试。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from app import desktop_launcher, paths

ROOT = Path(__file__).resolve().parent.parent.parent


def test_paths_source_mode_and_override(tmp_path, monkeypatch):
    monkeypatch.delenv("PAODAN_DATA_HOME", raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert paths.is_frozen() is False
    assert paths.bundle_root() == ROOT
    assert paths.user_data_root() == ROOT

    custom = tmp_path / "custom_data"
    monkeypatch.setenv("PAODAN_DATA_HOME", str(custom))
    assert paths.user_data_root() == custom.resolve()


def test_paths_frozen_isolation(tmp_path, monkeypatch):
    bundle_dir = tmp_path / "bundle_ro"
    local_app = tmp_path / "LocalAppData"
    bundle_dir.mkdir()
    local_app.mkdir()

    monkeypatch.delenv("PAODAN_DATA_HOME", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle_dir), raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))

    assert paths.is_frozen() is True
    assert paths.bundle_root() == bundle_dir.resolve()
    assert paths.user_data_root() == local_app / paths.APP_DATA_DIR_NAME
    assert paths.bundled_known_cases_path() == bundle_dir.resolve() / "data" / "known_cases.jsonl"


def test_desktop_selfcheck_passes():
    assert desktop_launcher.run_selfcheck() == 0


def test_single_instance_detection_and_stale_cleanup(tmp_path):
    data_root = tmp_path / "app_data"
    data_root.mkdir()

    # 陈旧死端口记录应被自动清理并返回 None
    stale_port = desktop_launcher._find_free_port(19765)
    inst_file = desktop_launcher.runtime_instance_file(data_root)
    inst_file.write_text(
        json.dumps({"pid": 999999, "url": f"http://127.0.0.1:{stale_port}", "port": stale_port}),
        encoding="utf-8",
    )
    assert desktop_launcher.find_running_instance(data_root, timeout=0.4) is None
    assert not inst_file.exists()

    # 真实运行中的本地服务实例应被识别
    port = desktop_launcher._find_free_port(19865)
    server = desktop_launcher.EmbeddedWorkbenchServer(
        db_path=data_root / "data" / "test.db",
        host="127.0.0.1",
        port=port,
        staging_root=data_root / "data" / "staging",
    )
    try:
        server.start()
        assert server.wait_ready(timeout=15.0)
        desktop_launcher._write_instance_file(data_root, server.url, port)
        found = desktop_launcher.find_running_instance(data_root, timeout=1.0)
        assert found is not None
        assert found["url"] == server.url
    finally:
        server.stop(timeout=5.0)
        desktop_launcher._remove_instance_file(data_root)


def test_windows_packaging_configs_present_and_valid():
    spec_path = ROOT / "packaging" / "windows" / "paodan_workbench.spec"
    iss_path = ROOT / "packaging" / "windows" / "paodan_workbench.iss"
    ps1_path = ROOT / "packaging" / "windows" / "build_windows_installer.ps1"
    bat_path = ROOT / "packaging" / "windows" / "build_windows_installer.bat"
    readme_path = ROOT / "packaging" / "windows" / "README.md"
    wf_path = ROOT / ".github" / "workflows" / "build-windows-installer.yml"

    for p in (spec_path, iss_path, ps1_path, bat_path, readme_path, wf_path):
        assert p.exists(), f"missing {p}"

    spec_text = spec_path.read_text(encoding="utf-8")
    assert "desktop_launcher.py" in spec_text
    assert 'collect_data_files("opencc")' in spec_text
    assert 'collect_data_files("tzdata")' in spec_text
    assert "console=False" in spec_text

    iss_text = iss_path.read_text(encoding="utf-8")
    assert "PrivilegesRequired=lowest" in iss_text
    assert "{autodesktop}" in iss_text
    assert "PaodanWorkbench.exe" in iss_text

    ps1_text = ps1_path.read_text(encoding="utf-8")
    assert "--selfcheck" in ps1_text
    assert "ISCC.exe" in ps1_text

    wf_data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    assert wf_data["jobs"]["build-windows"]["runs-on"] == "windows-latest"
    wf_raw = wf_path.read_text(encoding="utf-8")
    assert "build_windows_installer.ps1" in wf_raw
    assert "upload-artifact@v4" in wf_raw
