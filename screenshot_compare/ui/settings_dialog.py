"""设置对话框：ADB 路径、对比默认参数、界面尺寸。"""
from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from ..constants import (
    ALGO_MODE_LABELS,
    DEFAULT_DELTA_E,
    DEFAULT_SSIM_FLOOR,
    MODE_SMART,
    SIZE_SCALE,
    SIZE_STRATEGY_LABELS,
)


class SettingsDialog(QDialog):
    def __init__(
        self,
        adb_path: str,
        tolerance: int,
        size_strategy: str,
        thumb_size: int,
        algo_mode: str = MODE_SMART,
        delta_e: float = DEFAULT_DELTA_E,
        ssim_floor: float = DEFAULT_SSIM_FLOOR,
        auto_register: bool = True,
        ignore_noise: bool = True,
        edge_tolerance: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("设置")
        self.resize(560, 570)
        self._build_ui(adb_path, tolerance, size_strategy, thumb_size,
                       algo_mode, delta_e, ssim_floor, auto_register, ignore_noise,
                       edge_tolerance)

    def _build_ui(self, adb_path: str, tolerance: int, size_strategy: str,
                  thumb_size: int, algo_mode: str, delta_e: float,
                  ssim_floor: float, auto_register: bool, ignore_noise: bool,
                  edge_tolerance: bool) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(10)

        adb_group = QGroupBox("ADB")
        adb_form = QFormLayout(adb_group)
        row = QHBoxLayout()
        self._adb_edit = QLineEdit(adb_path)
        row.addWidget(self._adb_edit, 1)
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse_adb)
        row.addWidget(browse)
        adb_form.addRow("adb.exe 路径：", row)
        hint = QLabel("留空则自动在程序目录与系统 PATH 中查找。")
        hint.setStyleSheet("color: #768390;")
        adb_form.addRow("", hint)
        root.addWidget(adb_group)

        diff_group = QGroupBox("对比默认参数")
        diff_form = QFormLayout(diff_group)
        self._tolerance = QSpinBox()
        self._tolerance.setRange(0, 64)
        self._tolerance.setValue(tolerance)
        self._tolerance.setToolTip(
            "单通道差值超过该阈值的像素才计为差异；越大越宽松。仅本次会话生效，重开软件回到 5")
        diff_form.addRow("容差（0-64，仅本次会话）：", self._tolerance)
        self._strategy = QComboBox()
        for value, label in SIZE_STRATEGY_LABELS.items():
            self._strategy.addItem(label, value)
        idx = self._strategy.findData(size_strategy or SIZE_SCALE)
        self._strategy.setCurrentIndex(max(0, idx))
        diff_form.addRow("尺寸不一致时：", self._strategy)
        root.addWidget(diff_group)

        smart_group = QGroupBox("智能对比")
        smart_form = QFormLayout(smart_group)
        self._algo_mode = QComboBox()
        for value, label in ALGO_MODE_LABELS.items():
            self._algo_mode.addItem(label, value)
        idx = self._algo_mode.findData(algo_mode or MODE_SMART)
        self._algo_mode.setCurrentIndex(max(0, idx))
        self._algo_mode.setToolTip(
            "经典：逐通道像素差，最快；\n"
            "智能：感知色差 + 结构相似度，可忽略人眼不可辨的差异与压缩噪声")
        smart_form.addRow("对比算法：", self._algo_mode)

        self._delta_e = QDoubleSpinBox()
        self._delta_e.setRange(0.5, 20.0)
        self._delta_e.setSingleStep(0.5)
        self._delta_e.setDecimals(1)
        self._delta_e.setValue(delta_e)
        self._delta_e.setToolTip(
            "CIEDE2000 可感知色差阈值。2.3 为刚可分辨(JND)，越大越宽松")
        smart_form.addRow("色差阈值 ΔE：", self._delta_e)

        self._ssim = QDoubleSpinBox()
        self._ssim.setRange(0.5, 0.999)
        self._ssim.setSingleStep(0.01)
        self._ssim.setDecimals(3)
        self._ssim.setValue(ssim_floor)
        self._ssim.setToolTip(
            "局部结构相似度下限，低于此值判为结构变化；越大越严格")
        smart_form.addRow("结构相似度下限：", self._ssim)

        self._auto_register = QCheckBox("自动补偿整体微小位移（1~2px 截图抖动）")
        self._auto_register.setChecked(auto_register)
        smart_form.addRow("", self._auto_register)

        self._ignore_noise = QCheckBox("自动排除高置信度噪声（压缩/渐变抖动）")
        self._ignore_noise.setChecked(ignore_noise)
        smart_form.addRow("", self._ignore_noise)

        self._edge_tolerance = QCheckBox("边缘容错（忽略抗锯齿/亚像素边缘抖动）")
        self._edge_tolerance.setChecked(edge_tolerance)
        self._edge_tolerance.setToolTip(
            "只在两图同处都有边缘时才容错，新增的细线/色块等真实改动仍会保留")
        smart_form.addRow("", self._edge_tolerance)
        root.addWidget(smart_group)

        ui_group = QGroupBox("界面")
        ui_form = QFormLayout(ui_group)
        self._thumb = QSpinBox()
        self._thumb.setRange(40, 160)
        self._thumb.setSingleStep(8)
        self._thumb.setValue(thumb_size)
        self._thumb.setToolTip("列表缩略图边长（像素）")
        ui_form.addRow("列表缩略图大小：", self._thumb)
        root.addWidget(ui_group)

        root.addStretch(1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("保存")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _browse_adb(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 adb.exe", self._adb_edit.text(), "adb (adb.exe);;所有文件 (*)")
        if path:
            self._adb_edit.setText(path)

    def _on_accept(self) -> None:
        path = self._adb_edit.text().strip()
        if path:
            import os
            if not os.path.isfile(path):
                QMessageBox.warning(self, "提示", "指定的 adb.exe 不存在，请检查路径。")
                return
        self.accept()

    def values(self):
        return {
            "adb_path": self._adb_edit.text().strip(),
            "tolerance": self._tolerance.value(),
            "size_strategy": self._strategy.currentData(),
            "thumb_size": self._thumb.value(),
            "algo_mode": self._algo_mode.currentData(),
            "delta_e": self._delta_e.value(),
            "ssim_floor": self._ssim.value(),
"auto_register": self._auto_register.isChecked(),
            "ignore_noise": self._ignore_noise.isChecked(),
            "edge_tolerance": self._edge_tolerance.isChecked(),
        }