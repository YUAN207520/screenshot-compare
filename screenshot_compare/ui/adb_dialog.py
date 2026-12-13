"""ADB 截图对话框：设备连接、无线调试、截图并按设计稿文件名保存。"""
from __future__ import annotations

import os
import re
from typing import List, Optional

from PySide6.QtCore import QObject, QThread, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from ..core.adb_client import AdbClient, AdbDevice, AdbError
from ..core.image_loader import ImageItem

# 对话框关闭后仍在收尾的 adb 线程。必须由模块级容器持有 Python 引用，
# 否则 QThread/worker 会在运行中被 GC 回收（"Destroyed while still running"）。
_ORPHAN_THREADS: "set[tuple[QThread, QObject, QObject]]" = set()


class _Bridge(QObject):
    """把工作线程的信号转回主线程。

    worker 已 moveToThread 到子线程，若直接 connect 普通 Python 闭包，
    PySide6 会把闭包当作「与 worker 同线程」的槽，按 DirectConnection
    在子线程执行——闭包里一旦碰 QComboBox 等控件就是跨线程操作 UI，
    事件循环会卡死（表现为界面无响应）。
    这里用主线程创建的 QObject 做中转：worker -> bridge 是跨线程自动
    排队，bridge -> 槽在主线程连接，保证 UI 操作只发生在主线程。
    """

    ok = Signal(object)
    fail = Signal(str)

    def __init__(self) -> None:
        super().__init__()


class _Worker(QObject):
    """在线程中执行单个 adb 操作。"""

    finished = Signal(object)
    failed = Signal(str)

    def __init__(self, fn):
        super().__init__()
        self._fn = fn

    def run(self) -> None:
        try:
            result = self._fn()
        except AdbError as exc:
            self._safe_emit(self.failed, str(exc))
            return
        except Exception as exc:  # 防御：避免线程内异常静默
            self._safe_emit(self.failed, f"未知错误：{exc}")
            return
        self._safe_emit(self.finished, result)

    @staticmethod
    def _safe_emit(signal, payload) -> None:
        """对话框已关闭销毁时跳过发送，避免 RuntimeError。"""
        try:
            signal.emit(payload)
        except RuntimeError:
            pass


class AdbShotDialog(QDialog):
    """ADB 截图对话框。

    mode="targets"：从 A 组未匹配文件中选文件名保存截图（用于对比）
    mode="free"：自由命名保存（时间戳/自定义）
    """

    def __init__(
        self,
        adb_path: str,
        save_dir: str,
        targets: List[ImageItem],
        parent=None,
        mode: str = "targets",
        default_target: str = "",
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("ADB 截图")
        self.resize(620, 560)
        self._client = AdbClient(adb_path)
        self._devices: List[AdbDevice] = []
        self._live: set = set()  # 运行中的 (QThread, _Worker, _Bridge)，防止被 GC
        self._save_dir = save_dir
        self._targets = list(targets)
        self._mode = mode
        self._default_target = default_target
        self.saved_paths: List[str] = []
        self._batch_seq = 1
        self._batch_active = False
        self._batch_busy = False
        self._batch_base = ""

        self._batch_timer = QTimer(self)
        self._batch_timer.timeout.connect(self._batch_tick)

        self._build_ui()
        self._refresh_devices()

    # ------------------------------------------------------------ UI

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(8)

        # 设备
        dev_group = QGroupBox("设备")
        dev_layout = QFormLayout(dev_group)
        dev_row = QHBoxLayout()
        self._device_box = QComboBox()
        self._device_box.setMinimumWidth(300)
        dev_row.addWidget(self._device_box, 1)
        refresh_btn = QPushButton("刷新")
        refresh_btn.setFixedWidth(64)
        refresh_btn.clicked.connect(self._refresh_devices)
        dev_row.addWidget(refresh_btn)
        dev_layout.addRow("设备：", dev_row)

        net_row = QHBoxLayout()
        self._address_edit = QLineEdit()
        self._address_edit.setPlaceholderText("IP:端口，例如 192.168.1.20:5555")
        net_row.addWidget(self._address_edit, 1)
        connect_btn = QPushButton("连接")
        connect_btn.clicked.connect(self._connect_device)
        net_row.addWidget(connect_btn)
        disconnect_btn = QPushButton("断开")
        disconnect_btn.clicked.connect(self._disconnect_device)
        net_row.addWidget(disconnect_btn)
        dev_layout.addRow("无线调试：", net_row)

        self._resolution_label = QLabel("-")
        dev_layout.addRow("分辨率：", self._resolution_label)
        root.addWidget(dev_group)

        # 保存
        save_group = QGroupBox("保存")
        save_layout = QFormLayout(save_group)
        dir_row = QHBoxLayout()
        self._dir_edit = QLineEdit(self._save_dir)
        dir_row.addWidget(self._dir_edit, 1)
        browse_btn = QPushButton("浏览…")
        browse_btn.clicked.connect(self._browse_dir)
        dir_row.addWidget(browse_btn)
        save_layout.addRow("保存目录：", dir_row)

        self._name_box = QComboBox()
        self._name_box.setEditable(True)  # 允许手动修改，适配其他组别
        if self._mode == "targets":
            self._fill_targets()
            save_layout.addRow("目标文件名：", self._name_box)
            hint = QLabel("默认选中当前列表中的配对；可下拉选择其他待截图文件，或直接编辑文件名。")
        else:
            self._name_box.setEditText(self._default_free_name())
            save_layout.addRow("文件名：", self._name_box)
            hint = QLabel("可编辑文件名；不含扩展名，自动保存为 PNG。")
        hint.setStyleSheet("color: #768390;")
        save_layout.addRow("", hint)

        btn_row = QHBoxLayout()
        self._shot_btn = QPushButton("立即截图")
        self._shot_btn.setObjectName("PrimaryButton")
        self._shot_btn.clicked.connect(self._take_shot)
        btn_row.addWidget(self._shot_btn)
        self._batch_btn = QPushButton("开始连续截图")
        self._batch_btn.setCheckable(True)
        self._batch_btn.toggled.connect(self._toggle_batch)
        btn_row.addWidget(self._batch_btn)
        self._interval_box = QComboBox()
        for seconds in (1, 2, 3, 5, 10):
            self._interval_box.addItem(f"{seconds} 秒", seconds)
        self._interval_box.setCurrentIndex(1)
        self._interval_box.setToolTip("连续截图间隔")
        btn_row.addWidget(self._interval_box)
        save_layout.addRow("", btn_row)
        root.addWidget(save_group)

        # 日志
        log_group = QGroupBox("日志")
        log_layout = QVBoxLayout(log_group)
        self._log = QPlainTextEdit()
        self._log.setReadOnly(True)
        self._log.setMaximumBlockCount(2000)
        log_layout.addWidget(self._log)
        root.addWidget(log_group, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        root.addWidget(buttons)

        self._set_busy(False)

    def _fill_targets(self) -> None:
        self._name_box.clear()
        if self._targets:
            for item in self._targets:
                self._name_box.addItem(item.name, item.path)
            # 预选主窗口传入的当前配对文件
            if self._default_target:
                for i in range(self._name_box.count()):
                    path = self._name_box.itemData(i)
                    if path and os.path.basename(path) == self._default_target:
                        self._name_box.setCurrentIndex(i)
                        return
                # 下拉列表里没有该文件（如当前配对只有 B 图）：直接填入名称，允许重拍覆盖
                self._name_box.setEditText(self._default_target)
        else:
            self._name_box.addItem("（无未匹配的 A 组文件，请手动输入文件名）")
            self._name_box.setEditText(self._default_target or "")

    def _default_free_name(self) -> str:
        from datetime import datetime
        return "shot_" + datetime.now().strftime("%Y%m%d_%H%M%S")

    # ------------------------------------------------------------ 线程辅助

    def _set_busy(self, busy: bool) -> None:
        # 批量连拍期间禁止单张截图：两者都会 screencap 到同一目标文件，
        # 批量每个间隔结束后会走到这里，必须保持在批量期间禁用单张按钮。
        self._shot_btn.setEnabled(not busy and not self._batch_active)
        self._batch_btn.setEnabled(not busy or self._batch_active)
        self._device_box.setEnabled(not busy)
        self._name_box.setEnabled(not busy)

    def _run_async(self, fn, on_ok, on_fail=None) -> None:
        self._set_busy(True)
        # 不能设 self 为 parent：对话框销毁时若 QThread 仍在跑 subprocess，
        # C++ 侧会报 "QThread: Destroyed while thread is still running" 并闪退。
        # 这里让线程自持有生命周期，结束时自行 deleteLater。
        thread = QThread()
        worker = _Worker(fn)
        # 主线程创建的中转对象：所有 UI 回调必须经它排队回到主线程。
        bridge = _Bridge()
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        # 持有运行中的 thread/worker/bridge，避免未结束时被回收
        self._live.add((thread, worker, bridge))

        def cleanup() -> None:
            self._set_busy(False)
            thread.quit()

        def handle_ok(value) -> None:
            self._live.discard((thread, worker, bridge))
            cleanup()
            on_ok(value)

        def handle_fail(msg: str) -> None:
            self._live.discard((thread, worker, bridge))
            cleanup()
            self._log_line(f"[失败] {msg}")
            if on_fail:
                on_fail(msg)
            else:
                QMessageBox.warning(self, "ADB 错误", msg)

        # worker(bridge 属于主线程): 跨线程发射默认排队；显式指定 Queued
        # 连接，确保回调绝不在工作线程执行。
        worker.finished.connect(bridge.ok, Qt.QueuedConnection)
        worker.failed.connect(bridge.fail, Qt.QueuedConnection)
        bridge.ok.connect(handle_ok)
        bridge.fail.connect(handle_fail)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(bridge.deleteLater)
        thread.start()

    def _log_line(self, text: str) -> None:
        self._log.appendPlainText(text)

    # ------------------------------------------------------------ 设备操作

    def _refresh_devices(self) -> None:
        self._log_line("正在列出设备…")
        self._run_async(self._client.devices, self._on_devices, self._on_devices_failed)

    def _on_devices(self, devices: List[AdbDevice]) -> None:
        self._devices = devices
        current = self._device_box.currentData()
        self._device_box.clear()
        online = [d for d in devices if d.online]
        for dev in devices:
            suffix = "" if dev.online else f"（{dev.state}）"
            self._device_box.addItem(dev.label + suffix, dev.serial)
        if online:
            self._log_line(f"在线设备 {len(online)} 台：" + "、".join(d.label for d in online))
            if current:
                idx = self._device_box.findData(current)
                if idx >= 0:
                    self._device_box.setCurrentIndex(idx)
            self._query_resolution()
        elif devices:
            self._log_line("设备存在但未就绪（可能未授权 USB 调试）。")
            self._resolution_label.setText("-")
        else:
            self._log_line("未发现设备。请检查 USB 连接或使用无线调试。")
            self._resolution_label.setText("-")

    def _on_devices_failed(self, _msg: str) -> None:
        self._resolution_label.setText("-")

    def _current_serial(self) -> str:
        return str(self._device_box.currentData() or "")

    def _query_resolution(self) -> None:
        serial = self._current_serial()
        if not serial:
            return
        self._run_async(
            lambda: self._client.resolution(serial),
            lambda res: self._resolution_label.setText(str(res)),
            lambda _msg: self._resolution_label.setText("未知"),
        )

    def _connect_device(self) -> None:
        address = self._address_edit.text().strip()
        if not address:
            QMessageBox.information(self, "提示", "请输入 IP:端口，例如 192.168.1.20:5555")
            return
        self._log_line(f"正在连接 {address} …")
        self._run_async(
            lambda: self._client.connect(address),
            lambda out: (self._log_line(str(out)), self._refresh_devices()),
        )

    def _disconnect_device(self) -> None:
        address = self._address_edit.text().strip() or self._current_serial()
        if not address:
            QMessageBox.information(self, "提示", "请输入要断开的 IP:端口")
            return
        self._run_async(
            lambda: self._client.disconnect(address),
            lambda out: (self._log_line(str(out)), self._refresh_devices()),
        )

    # ------------------------------------------------------------ 截图

    def _browse_dir(self) -> None:
        start = self._dir_edit.text().strip() or self._save_dir
        path = QFileDialog.getExistingDirectory(self, "选择保存目录", start)
        if path:
            self._dir_edit.setText(path)

    def save_dir(self) -> str:
        """当前对话框内的保存目录（供主窗口回填 B 组目录）。"""
        return self._dir_edit.text().strip()

    def _target_path(self) -> Optional[str]:
        name = self._name_box.currentText().strip()
        if not name or name.startswith("（"):
            QMessageBox.warning(self, "提示", "请选择或输入文件名。")
            return None
        stem = os.path.splitext(os.path.basename(name))[0]
        stem = re.sub(r'[<>:"/\\|?*]', "_", stem)
        if not stem:
            QMessageBox.warning(self, "提示", "文件名无效。")
            return None
        directory = self._dir_edit.text().strip()
        if not directory:
            QMessageBox.warning(self, "提示", "请选择保存目录。")
            return None
        os.makedirs(directory, exist_ok=True)
        return os.path.join(directory, stem + ".png")

    def _take_shot(self) -> None:
        serial = self._current_serial()
        if not serial:
            QMessageBox.warning(self, "提示", "未选择设备，请先刷新设备列表。")
            return
        target = self._target_path()
        if not target:
            return
        existing = os.path.isfile(target)
        self._log_line(f"正在截图 {serial} → {target}")
        self._run_async(
            lambda: self._client.screencap(serial),
            lambda data: self._save_shot(data, target, existing),
        )

    def _save_shot(self, data: bytes, target: str, existed: bool,
                   from_batch: bool = False) -> None:
        from ..core.adb_client import is_valid_png
        # screencap 已在后台线程做过 verify_decode 完整校验；这里只做
        # 便宜的签名/IEND 检查，避免在主线程对整张 PNG 再解码一次
        # （连续截图间隔仅 1 秒，主线程解码会造成可感知卡顿）。
        if not is_valid_png(data, verify_decode=False):
            self._log_line(f"[失败] 截图数据不完整，已丢弃（{len(data)} 字节）")
            if from_batch:
                self._stop_batch()
            else:
                QMessageBox.warning(self, "截图失败", "设备返回的截图数据不完整，请重试。")
            return
        try:
            with open(target, "wb") as f:
                f.write(data)
        except OSError as exc:
            self._log_line(f"[失败] 保存失败：{exc}")
            if from_batch:
                self._stop_batch()
            else:
                QMessageBox.warning(self, "保存失败", str(exc))
            return
        self.saved_paths.append(target)
        note = "（已覆盖原文件）" if existed else ""
        self._log_line(f"[成功] 已保存 {target}  {len(data) / 1024:.0f} KB {note}")
        # 仅单张截图时消费掉已完成的待截图项；连续截图不改动下拉列表
        if self._mode == "targets" and not from_batch:
            idx = self._name_box.currentIndex()
            matched = idx >= 0 and self._name_box.itemData(idx)
            if matched:
                self._name_box.removeItem(idx)
                if self._name_box.count() == 0:
                    self._fill_targets()
                else:
                    self._name_box.setCurrentIndex(min(idx, self._name_box.count() - 1))

    def _toggle_batch(self, checked: bool) -> None:
        if not checked:
            self._stop_batch()
            return
        if not self._current_serial():
            QMessageBox.warning(self, "提示", "未选择设备，请先刷新设备列表。")
            self._uncheck_batch()
            return
        if not self._dir_edit.text().strip():
            QMessageBox.warning(self, "提示", "请选择保存目录。")
            self._uncheck_batch()
            return
        self._batch_active = True
        self._batch_busy = False
        self._shot_btn.setEnabled(False)   # 批量期间禁止单张截图
        self._batch_btn.setText("停止连续截图")
        self._batch_seq = 1
        self._batch_base = self._resolve_base_name()
        self._log_line(f"开始连续截图（前缀 {self._batch_base}，间隔 "
                       f"{self._interval_box.currentData()} 秒）")
        self._batch_timer.start(int(self._interval_box.currentData()) * 1000)
        self._batch_tick()

    def _uncheck_batch(self) -> None:
        """取消勾选「连续截图」按钮而不递归触发 toggled 处理。"""
        self._batch_btn.blockSignals(True)
        self._batch_btn.setChecked(False)
        self._batch_btn.blockSignals(False)

    def _stop_batch(self) -> None:
        """停止连续截图；取消定时器并复位状态。"""
        was_active = self._batch_active
        self._batch_active = False
        self._batch_timer.stop()
        self._batch_base = ""
        self._batch_btn.setText("开始连续截图")
        self._uncheck_batch()
        self._batch_btn.setEnabled(True)
        self._shot_btn.setEnabled(True)   # 退出批量后恢复单张截图
        if was_active:
            self._log_line("已停止连续截图")

    def _resolve_base_name(self) -> str:
        if self._mode == "targets" and self._name_box.count() > 0:
            name = os.path.splitext(os.path.basename(self._name_box.currentText()))[0]
        else:
            name = self._name_box.currentText().strip() or self._default_free_name()
        return re.sub(r'[<>:"/\\|?*]', "_", name)

    def _batch_tick(self) -> None:
        if not self._batch_active or self._batch_busy:
            return  # 上一张未完成：跳过本次，避免并发覆盖
        serial = self._current_serial()
        if not serial:
            self._stop_batch()
            return
        name = self._batch_base or self._resolve_base_name()
        target = os.path.join(
            self._dir_edit.text().strip(), f"{name}_{self._batch_seq:03d}.png")
        self._batch_seq += 1
        self._log_line(f"连续截图 → {os.path.basename(target)}")
        self._batch_busy = True
        self._run_async(
            lambda: self._client.screencap(serial),
            lambda data: self._on_batch_shot(data, target),
            self._on_batch_failed,
        )

    def _on_batch_shot(self, data: bytes, target: str) -> None:
        self._batch_busy = False
        if not self._batch_active:
            return
        self._save_shot(data, target, False, from_batch=True)

    def _on_batch_failed(self, msg: str) -> None:
        self._batch_busy = False
        if not self._batch_active:
            return
        # 连续截图期间不弹模态框（会嵌套事件循环导致无法停止），只记日志并自动停止
        self._log_line(f"[连续截图失败] {msg}")
        self._stop_batch()

# ------------------------------------------------------------ 关闭

    def _shutdown_workers(self) -> None:
        """断开仍在运行任务的信号；不 wait、也不丢弃线程引用。

        adb 调用是阻塞 subprocess，无法中断。这里的关键是：
        - 不 wait：串行等待会让对话框关闭时假死数秒；
        - 不 clear：一旦丢掉 _live 里的引用且 worker 无 parent，正在执行的
          PyObject 会被 GC 回收，直接崩溃。改为移交 _ORPHAN_THREADS 托管，
          线程结束后再释放引用。
        必须断开信号，否则回调会投递到已销毁的对话框。
        """
        for thread, worker, bridge in list(self._live):
            thread.quit()
            # 断开 worker -> bridge 与 bridge -> 回调两段，避免信号投递到
            # 已销毁的对话框；bridge 属于主线程，由 _ORPHAN_THREADS 一并托管。
            for sig in (worker.finished, worker.failed, bridge.ok, bridge.fail):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass

            def _release(t=thread, w=worker, b=bridge) -> None:
                _ORPHAN_THREADS.discard((t, w, b))

            # 交给模块级容器托管，直到线程真正结束才释放引用
            _ORPHAN_THREADS.add((thread, worker, bridge))
            try:
                thread.finished.connect(_release)
            except RuntimeError:
                _ORPHAN_THREADS.discard((thread, worker, bridge))
            self._live.discard((thread, worker, bridge))

    def closeEvent(self, event) -> None:
        self._batch_active = False
        self._batch_timer.stop()
        self._shutdown_workers()
        super().closeEvent(event)

    def reject(self) -> None:
        self._batch_active = False
        self._batch_timer.stop()
        self._shutdown_workers()
        super().reject()