"""关于对话框的回归测试：版本解析、界面构建、更新检查分支。"""
from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["SC_SETTINGS_ORG"] = "ScreenshotCompareTest"
os.environ["SC_SETTINGS_APP"] = "About"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication

from screenshot_compare.constants import (
    APP_VERSION,
    GITHUB_LATEST_RELEASE_API,
    GITHUB_REPO_URL,
)
from screenshot_compare.ui.about_dialog import AboutDialog, _version_tuple


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 版本解析
def test_version_tuple_parsing():
    assert _version_tuple("1.0.0") == (1, 0, 0)
    assert _version_tuple("v1.2.3") == (1, 2, 3)
    assert _version_tuple("v1.2.3-beta") == (1, 2, 3)
    assert _version_tuple("") == (0,)


def test_version_compare_newer_and_same():
    assert _version_tuple("v1.10.0") > _version_tuple(APP_VERSION)
    assert not _version_tuple(f"v{APP_VERSION}") > _version_tuple(APP_VERSION)
    # 数字比较而非字符串比较：v1.10 > v1.9
    assert _version_tuple("v1.10.0") > _version_tuple("v1.9.0")


def test_constants_consistent():
    assert GITHUB_REPO_URL.startswith("https://github.com/")
    assert "/releases/latest" in GITHUB_LATEST_RELEASE_API
    assert APP_VERSION


# ---------------------------------------------------------------- 界面构建
def test_about_dialog_builds(app):
    dlg = AboutDialog()
    assert "关于" in dlg.windowTitle()
    assert dlg.width() > 0
    # 检查更新按钮可点击（未在检查中）
    btn = [b for b in dlg.findChildren(type(dlg._check_btn))
           if b.text() == "检查更新"]
    assert btn and btn[0].isEnabled()
    dlg.close()


def test_update_check_up_to_date_branch(app):
    dlg = AboutDialog()
    dlg._on_release({"tag_name": f"v{APP_VERSION}", "html_url": GITHUB_REPO_URL})
    assert "已是最新版本" in dlg._update_label.text()
    assert dlg._check_btn.isEnabled()
    assert dlg._check_btn.text() == "检查更新"
    dlg.close()


def test_update_check_newer_branch(app, monkeypatch):
    opened = {}

    def fake_open(url: str) -> None:
        opened["url"] = url

    monkeypatch.setattr("screenshot_compare.ui.about_dialog._open_url", fake_open)

    dlg = AboutDialog()
    dlg._on_release({
        "tag_name": "v99.0.0",
        "html_url": "https://github.com/example/releases/tag/v99.0.0",
    })
    assert "发现新版本" in dlg._update_label.text()
    assert dlg._check_btn.text() == "打开下载页"
    # 点击按钮应打开 Release 页
    dlg._check_btn.click()
    assert opened["url"].endswith("v99.0.0")
    dlg.close()


def test_update_check_failure_resets_ui(app):
    dlg = AboutDialog()
    dlg._check_btn.setEnabled(False)
    dlg._on_check_failed("网络不可用")
    assert "检查失败" in dlg._update_label.text()
    assert dlg._check_btn.isEnabled()
    assert dlg._check_btn.text() == "检查更新"
    dlg.close()


def test_no_release_hint_points_to_releases(app):
    dlg = AboutDialog()
    dlg._on_check_failed("未发布任何 Release")
    assert "发布页" in dlg._update_label.text()
    dlg.close()