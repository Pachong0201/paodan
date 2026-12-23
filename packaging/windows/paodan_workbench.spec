# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 6 onedir spec for Paodan 报社爆料筛选操作台 (Windows GUI, no console)."""
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

SPEC_DIR = Path(SPECPATH).resolve()
ROOT = SPEC_DIR.parents[1]

datas = []
datas += collect_data_files("opencc")
datas += collect_data_files("tzdata")
datas += collect_data_files("docx")

project_datas = [
    (ROOT / "config", "config"),
    (ROOT / "prompts", "prompts"),
    (ROOT / "data" / "known_cases.jsonl", "data"),
    (ROOT / "app" / "dashboard" / "templates", "app/dashboard/templates"),
    (ROOT / "app" / "dashboard" / "static", "app/dashboard/static"),
    (ROOT / "assets" / "paodan_workbench.ico", "assets"),
    (ROOT / "assets" / "paodan_workbench.png", "assets"),
]
for src, dst in project_datas:
    if src.exists():
        datas.append((str(src), dst))

hiddenimports = (
    collect_submodules("uvicorn")
    + collect_submodules("app")
    + [
        "multipart",
        "python_multipart",
        "starlette",
        "fastapi",
        "jinja2",
        "fitz",
        "pypdf",
        "docx",
        "openpyxl",
        "PIL",
        "yaml",
        "dotenv",
        "opencc",
        "requests",
        "zoneinfo",
        "tzdata",
        "tkinter",
        "tkinter.messagebox",
        "sqlite3",
    ]
)

a = Analysis(
    [str(ROOT / "app" / "desktop_launcher.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "tests"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PaodanWorkbench",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(ROOT / "assets" / "paodan_workbench.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="PaodanWorkbench",
)
