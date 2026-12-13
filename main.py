"""多截图批量对比工具 —— 入口。"""
import sys
import traceback

from PySide6.QtCore import QThread, QTimer, qInstallMessageHandler
from PySide6.QtWidgets import QApplication

from screenshot_compare.config import APP_NAME, apply_app_style
from screenshot_compare.ui.main_window import MainWindow

_LAST_EXC_SIGNATURE: list = [None]


def _qt_message_handler(mode, context, message: str) -> None:
    """捕获 Qt 侧转发的 Python 异常。

    PySide6 里槽函数的未捕获异常不一定走 sys.excepthook，而是以
    Qt Critical 消息的形式打出来（「Error calling Python override」）。
    这里识别后重新走 excepthook，避免界面「点了没反应」却无任何提示。
    """
    text = message or ""
    if "Error calling Python override" not in text and "Traceback (most recent call last)" not in text:
        return
    # 同一异常可能被 Qt 分多条消息重复上报，用首行做去重
    head = text.strip().splitlines()[0] if text.strip() else ""
    if _LAST_EXC_SIGNATURE[0] == head:
        return
    _LAST_EXC_SIGNATURE[0] = head
    sys.stderr.write(text.rstrip() + "\n")
    # 可能来自工作线程：QTimer 只能在主线程用，否则直接弹窗又怕重入
    app = QApplication.instance()
    if app is not None and QThread.currentThread() is app.thread():
        # 正在 Qt 内部回调中，直接弹模态框会重入；挪到事件循环下一轮再提示
        QTimer.singleShot(0, lambda: _show_error_dialog(RuntimeError(head)))


def _show_error_dialog(exc: BaseException) -> None:
    try:
        from PySide6.QtWidgets import QMessageBox
        if QApplication.instance() is None:
            return
        parent = QApplication.activeWindow()
        QMessageBox.critical(
            parent, "未处理的异常",
            "".join(traceback.format_exception_only(type(exc), exc))
            + "\n详细信息已输出到控制台。")
    except Exception:  # 异常处理本身不能再抛
        pass


def _install_excepthook() -> None:
    """把槽函数里的未捕获异常显式打出来并弹窗。

    PySide6 默认会静默吞掉 Python 槽函数抛出的异常：界面表现为「点了
    没反应」或「卡死」，用户和排查者都无从得知发生了什么。
    """

    def hook(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        traceback.print_exception(exc_type, exc_value, exc_tb, file=sys.stderr)
        _show_error_dialog(exc_value)

    sys.excepthook = hook
    qInstallMessageHandler(_qt_message_handler)


def main() -> int:
    _install_excepthook()
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("ScreenshotCompare")

    from screenshot_compare.ui.assets import app_icon

    # 图标必须在任何窗口显示前设置；app 级设置后所有窗口自动继承，
    # 无需再逐个 setWindowIcon。
    icon = app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)

    # 启动流程本身约 0.6s，闪屏会额外制造 0.7s 的强制停留与淡出等待，
    # 反而让「启动很快」变成「启动很慢」。直接显示主窗口。
    apply_app_style(app)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())