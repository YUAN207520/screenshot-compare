"""应用图标资源。兼容源码运行与 PyInstaller 打包（_MEIPASS）。"""
from __future__ import annotations

import os
import sys

from PySide6.QtGui import QIcon


def _asset_dir() -> str:
    """资源目录。"""
    base = getattr(sys, "_MEIPASS", "")
    if base:
        return os.path.join(base, "assets")
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "assets")


def icon_path(name: str = "icon.ico") -> str:
    return os.path.join(_asset_dir(), name)


def app_icon() -> QIcon:
    """应用图标。文件缺失时返回空 QIcon（Qt 会回退到默认图标）。"""
    path = icon_path()
    if os.path.isfile(path):
        return QIcon(path)
    return QIcon()