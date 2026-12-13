"""关于对话框：版本信息、简介、开源说明与更新检查。"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from ..constants import (
    APP_DESCRIPTION,
    APP_NAME,
    APP_VERSION,
    GITHUB_LATEST_RELEASE_API,
    GITHUB_OWNER_REPO,
    GITHUB_RELEASES_URL,
    GITHUB_REPO_URL,
    LICENSE_NAME,
)
from .assets import app_icon
from .style import ACCENT

# HTTP 头必须是 latin-1，APP_NAME 是中文，只能使用 ASCII 标识
_UA = f"screenshot-compare/{APP_VERSION}"
_TIMEOUT_SEC = 8


def _version_tuple(text: str) -> tuple:
    """把 'v1.2.3' / '1.2.3-beta' 解析成可比较的数字元组。"""
    nums = re.findall(r"\d+", text or "")
    return tuple(int(n) for n in nums[:4]) if nums else (0,)


def _open_url(url: str) -> None:
    QDesktopServices.openUrl(url)


class _ReleaseSignals(QObject):
    done = Signal(object)   # dict | None
    failed = Signal(str)


class _ReleaseTask(QRunnable):
    """后台请求 GitHub 最新 Release。"""

    def __init__(self, signals: _ReleaseSignals) -> None:
        super().__init__()
        self._signals = signals

    def run(self) -> None:
        request = urllib.request.Request(
            GITHUB_LATEST_RELEASE_API,
            headers={
                "User-Agent": _UA,
                "Accept": "application/vnd.github+json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=_TIMEOUT_SEC) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            msg = "未发布任何 Release" if exc.code == 404 else f"HTTP {exc.code}"
            self._signals.failed.emit(msg)
            return
        except (urllib.error.URLError, TimeoutError, OSError):
            self._signals.failed.emit("网络不可用")
            return
        except ValueError:
            # 含 JSON 解析失败与非法响应内容
            self._signals.failed.emit("响应格式异常")
            return
        try:
            self._signals.done.emit(payload if isinstance(payload, dict) else None)
        except RuntimeError:
            pass


class AboutDialog(QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"关于 {APP_NAME}")
        self.setModal(True)
        self.setFixedWidth(560)
        self._signals: _ReleaseSignals | None = None
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(12)
        root.setContentsMargins(20, 18, 20, 14)

        header = QHBoxLayout()
        header.setSpacing(14)
        icon = app_icon()
        if not icon.isNull():
            icon_label = QLabel()
            icon_label.setPixmap(icon.pixmap(56, 56))
            icon_label.setFixedSize(56, 56)
            header.addWidget(icon_label)

        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        name = QLabel(APP_NAME)
        name.setObjectName("SectionTitle")
        name.setStyleSheet("font-size: 16px;")
        title_box.addWidget(name)
        version = QLabel(f"版本 {APP_VERSION}")
        version.setStyleSheet("color: #768390;")
        title_box.addWidget(version)
        header.addLayout(title_box, 1)
        root.addLayout(header)

        desc = QLabel(APP_DESCRIPTION)
        desc.setWordWrap(True)
        desc.setStyleSheet("color: #adbac7;")
        root.addWidget(desc)

        portable = QLabel("绿色免安装：解压即用，无需安装流程。")
        portable.setWordWrap(True)
        portable.setStyleSheet("color: #adbac7;")
        root.addWidget(portable)

        divider = QLabel()
        divider.setFixedHeight(1)
        divider.setStyleSheet("background: #30363d;")
        root.addWidget(divider)

        root.addWidget(self._section_title("开源说明"))
        license_label = QLabel(
            f"本项目以 <b>{LICENSE_NAME}</b> 许可证开源，可自由使用、修改与分发，"
            "请保留版权与许可声明。")
        license_label.setWordWrap(True)
        license_label.setStyleSheet("color: #adbac7;")
        root.addWidget(license_label)

        link_row = QHBoxLayout()
        link_row.setSpacing(8)
        repo_link = QLabel(
            f'GitHub：<a style="color:{ACCENT};" href="{GITHUB_REPO_URL}">'
            f'{GITHUB_OWNER_REPO}</a>')
        repo_link.setTextFormat(Qt.RichText)
        repo_link.setTextInteractionFlags(
            Qt.TextBrowserInteraction | Qt.LinksAccessibleByMouse)
        repo_link.setOpenExternalLinks(True)
        repo_link.setToolTip(GITHUB_REPO_URL)
        link_row.addWidget(repo_link)
        link_row.addStretch(1)
        releases_btn = QPushButton("发布页")
        releases_btn.setToolTip(GITHUB_RELEASES_URL)
        releases_btn.clicked.connect(lambda: _open_url(GITHUB_RELEASES_URL))
        link_row.addWidget(releases_btn)
        root.addLayout(link_row)

        root.addWidget(self._section_title("更新检查"))
        check_row = QHBoxLayout()
        check_row.setSpacing(8)
        self._check_btn = QPushButton("检查更新")
        self._check_btn.clicked.connect(self._check_updates)
        check_row.addWidget(self._check_btn)
        self._update_label = QLabel("")
        self._update_label.setWordWrap(True)
        self._update_label.setStyleSheet("color: #768390;")
        check_row.addWidget(self._update_label, 1)
        root.addLayout(check_row)

        root.addStretch(1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("关闭")
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    @staticmethod
    def _section_title(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("SectionTitle")
        return label

    # ------------------------------------------------------------ 更新检查

    def _check_updates(self) -> None:
        self._check_btn.setEnabled(False)
        self._update_label.setText("正在检查…")
        self._update_label.setStyleSheet("color: #768390;")

        signals = _ReleaseSignals(self)
        signals.done.connect(self._on_release)
        signals.failed.connect(self._on_check_failed)
        self._signals = signals  # 保活
        QThreadPool.globalInstance().start(_ReleaseTask(signals))

    def _reset_check_btn(self) -> None:
        self._check_btn.setEnabled(True)
        self._check_btn.setText("检查更新")

    def _on_release(self, release) -> None:
        self._reset_check_btn()
        if not release:
            self._update_label.setText("未获取到版本信息")
            self._update_label.setStyleSheet("color: #d29922;")
            return
        tag = str(release.get("tag_name") or release.get("name") or "").strip()
        if not tag:
            self._update_label.setText("未获取到版本号")
            self._update_label.setStyleSheet("color: #d29922;")
            return
        if _version_tuple(tag) > _version_tuple(APP_VERSION):
            release_url = release.get("html_url") or GITHUB_RELEASES_URL
            self._update_label.setText(
                f'发现新版本 <a style="color:{ACCENT};" href="{release_url}">{tag}</a>'
                f'（当前 v{APP_VERSION}）')
            self._update_label.setTextFormat(Qt.RichText)
            self._update_label.setTextInteractionFlags(
                Qt.TextBrowserInteraction | Qt.LinksAccessibleByMouse)
            self._update_label.setOpenExternalLinks(True)
            self._update_label.setStyleSheet("color: #e6edf3;")
            self._check_btn.setText("打开下载页")
            self._check_btn.clicked.disconnect()
            self._check_btn.clicked.connect(lambda: _open_url(release_url))
            self._check_btn.setEnabled(True)
        else:
            self._update_label.setText(f"已是最新版本（v{APP_VERSION}）")
            self._update_label.setStyleSheet("color: #2ea043;")

    def _on_check_failed(self, reason: str) -> None:
        self._reset_check_btn()
        if "未发布" in reason:
            self._update_label.setText(f"{reason}，可前往发布页查看")
        else:
            self._update_label.setText(f"检查失败：{reason}，可稍后重试")
        self._update_label.setStyleSheet("color: #d29922;")