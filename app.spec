# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：生成单目录版 exe。

用法：
    打包：  build.bat
    或：    pyinstaller app.spec --noconfirm
产物：dist/多截图批量对比工具/多截图批量对比工具.exe
"""

block_cipher = None

a = Analysis(
    ["main.py"],
    pathex=["."],
    binaries=[],
    datas=[("assets/icon.ico", "assets"), ("assets/icon_256.png", "assets")],
    hiddenimports=["PIL._imaging", "numpy"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "matplotlib",
        "pytest",
        "PySide6.Qt3DCore",
        "PySide6.Qt3DRender",
        "PySide6.QtCharts",
        "PySide6.QtDataVisualization",
        "PySide6.QtMultimedia",
        "PySide6.QtPdf",
        "PySide6.QtQuick",
        "PySide6.QtQuick3D",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtWebChannel",
        "PySide6.QtRemoteObjects",
        "PySide6.QtScxml",
        "PySide6.QtSensors",
        "PySide6.QtSerialPort",
        "PySide6.QtStateMachine",
        "PySide6.QtTest",
        "PySide6.QtTextToSpeech",
        "PySide6.QtWebSockets",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="多截图批量对比工具",
    icon="assets/icon.ico",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="多截图批量对比工具",
)

# 复制软件自带的 adb（若存在）到产物根目录，作为无 ADB 环境时的兜底
import os as _os
import shutil as _shutil

_bundled_src = _os.path.join(SPECPATH, "bundled_adb")
if _os.path.isdir(_bundled_src):
    _bundled_dst = _os.path.join(DISTPATH, "多截图批量对比工具", "bundled_adb")
    if _os.path.isdir(_bundled_dst):
        _shutil.rmtree(_bundled_dst, ignore_errors=True)
    _shutil.copytree(_bundled_src, _bundled_dst)