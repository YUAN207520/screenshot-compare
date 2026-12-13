"""批量导出对话框。"""
from __future__ import annotations


from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from ..core.exporter import ExportOptions


class ExportDialog(QDialog):
    def __init__(self, default_dir: str, item_count: int, only_diff_default: bool = True, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("批量导出")
        self.resize(520, 380)
        self._build_ui(default_dir, item_count, only_diff_default)

    def _build_ui(self, default_dir: str, item_count: int, only_diff_default: bool) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(8)

        dir_group = QGroupBox("输出目录")
        dir_layout = QHBoxLayout(dir_group)
        self._dir_edit = QLineEdit(default_dir)
        dir_layout.addWidget(self._dir_edit, 1)
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse)
        dir_layout.addWidget(browse)
        root.addWidget(dir_group)

        content_group = QGroupBox("导出内容")
        form = QFormLayout(content_group)
        self._annotated = QCheckBox("差异标注图（高亮 + 区域序号 + 统计条）")
        self._annotated.setChecked(True)
        form.addRow(self._annotated)
        self._heat = QCheckBox("差异高亮图（黑底纯差异，可继续叠加）")
        self._heat.setChecked(False)
        form.addRow(self._heat)
        self._side = QCheckBox("并排对比图")
        self._side.setChecked(False)
        form.addRow(self._side)
        self._boxes = QCheckBox("标注图中绘制区域边框与序号")
        self._boxes.setChecked(True)
        form.addRow(self._boxes)
        self._csv = QCheckBox("CSV 报告（全部配对明细）")
        self._csv.setChecked(True)
        form.addRow(self._csv)
        root.addWidget(content_group)

        scope_group = QGroupBox("范围")
        scope_layout = QVBoxLayout(scope_group)
        self._only_diff = QCheckBox(f"仅导出有差异/异常的项（共 {item_count} 对）")
        self._only_diff.setChecked(only_diff_default)
        scope_layout.addWidget(self._only_diff)
        root.addWidget(scope_group)

        hint = QLabel("目录结构：diff/  heat/  side/  report.csv")
        hint.setStyleSheet("color: #768390;")
        root.addWidget(hint)
        root.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("开始导出")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _browse(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择导出目录", self._dir_edit.text())
        if path:
            self._dir_edit.setText(path)

    def _on_accept(self) -> None:
        if not self._dir_edit.text().strip():
            QMessageBox.warning(self, "提示", "请选择输出目录。")
            return
        if not (self._annotated.isChecked() or self._heat.isChecked()
                or self._side.isChecked() or self._csv.isChecked()):
            QMessageBox.warning(self, "提示", "请至少选择一项导出内容。")
            return
        self.accept()

    def output_dir(self) -> str:
        return self._dir_edit.text().strip()

    def options(self) -> ExportOptions:
        return ExportOptions(
            export_annotated=self._annotated.isChecked(),
            export_heat=self._heat.isChecked(),
            export_side=self._side.isChecked(),
            export_csv=self._csv.isChecked(),
            only_diff=self._only_diff.isChecked(),
            draw_boxes=self._boxes.isChecked(),
        )