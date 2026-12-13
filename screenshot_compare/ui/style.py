"""界面配色与全局样式。"""

# 主题色
ACCENT = "#2f81f7"
DIFF_COLOR = "#e5484d"
PASS_COLOR = "#2ea043"
WARN_COLOR = "#d29922"
MISMATCH_COLOR = "#8b949e"
IGNORE_COLOR = "#3fb950"

DIFF_OVERLAY_RGBA = (229, 72, 77, 140)
IGNORE_FILL_RGBA = (63, 185, 80, 60)
IGNORE_BORDER_RGBA = (63, 185, 80, 220)

GLOBAL_QSS = """
QMainWindow, QDialog {
    background: #1c2128;
    color: #e6edf3;
}
QWidget {
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 12px;
}
QWidget#ContentArea {
    background: #161b22;
}
QToolBar {
    background: #21262d;
    border-bottom: 1px solid #30363d;
    spacing: 6px;
    padding: 4px 8px;
}
QToolBar QToolButton, QPushButton {
    background: #2d333b;
    color: #e6edf3;
    border: 1px solid #444c56;
    border-radius: 4px;
    padding: 4px 10px;
}
QToolBar QToolButton:hover, QPushButton:hover {
    background: #373e47;
    border-color: #768390;
}
QPushButton:checked {
    background: #2f81f7;
    border-color: #2f81f7;
    color: #ffffff;
    font-weight: 600;
}
QPushButton:checked:hover {
    background: #4a95f9;
    border-color: #4a95f9;
}
QPushButton:disabled, QToolButton:disabled {
    color: #636e7b;
    background: #262c34;
    border-color: #373e47;
}
QPushButton#PrimaryButton {
    background: #2f81f7;
    border: 1px solid #2f81f7;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#PrimaryButton:hover {
    background: #4a95f9;
}
QPushButton#DangerButton {
    background: #b62324;
    border: 1px solid #b62324;
    color: #ffffff;
}
QMenuBar {
    background: #21262d;
    color: #e6edf3;
}
QMenuBar::item:selected {
    background: #30363d;
}
QMenu {
    background: #21262d;
    color: #e6edf3;
    border: 1px solid #30363d;
}
QMenu::item:selected {
    background: #2f81f7;
}
QStatusBar {
    background: #21262d;
    color: #adbac7;
    border-top: 1px solid #30363d;
}
QStatusBar::item {
    border: none;
}
QLabel {
    color: #adbac7;
}
QLabel#SectionTitle {
    color: #e6edf3;
    font-weight: 600;
    font-size: 13px;
}
QListWidget, QTableWidget, QTreeWidget {
    background: #161b22;
    color: #e6edf3;
    border: 1px solid #30363d;
    outline: none;
}
QListWidget::item {
    padding: 4px;
    border-bottom: 1px solid #21262d;
}
QListWidget::item:selected {
    background: #1f3a5f;
}
QHeaderView::section {
    background: #21262d;
    color: #adbac7;
    border: none;
    border-right: 1px solid #30363d;
    padding: 4px;
}
QLineEdit, QSpinBox, QComboBox {
    background: #22272e;
    color: #e6edf3;
    border: 1px solid #444c56;
    border-radius: 4px;
    padding: 3px 6px;
    selection-background-color: #2f81f7;
}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus {
    border-color: #2f81f7;
}
QComboBox QAbstractItemView {
    background: #22272e;
    color: #e6edf3;
    selection-background-color: #2f81f7;
    border: 1px solid #444c56;
}
/* ---- 滑块（透明度等） ---- */
QSlider {
    min-height: 18px;
}
QSlider::groove:horizontal {
    height: 4px;
    background: #2d333b;
    border-radius: 2px;
}
QSlider::sub-page:horizontal {
    background: #2f81f7;
    border-radius: 2px;
}
QSlider::handle:horizontal {
    background: #e6edf3;
    border: 1px solid #2f81f7;
    width: 12px;
    height: 12px;
    margin: -6px 0;
    border-radius: 7px;
}
QSlider::handle:horizontal:hover {
    background: #ffffff;
    border-color: #4a95f9;
}
QSlider::handle:horizontal:pressed {
    background: #2f81f7;
    border-color: #2f81f7;
}
QSlider::groove:vertical {
    width: 4px;
    background: #2d333b;
    border-radius: 2px;
}
QSlider::add-page:vertical {
    background: #2f81f7;
    border-radius: 2px;
}
QSlider::handle:vertical {
    background: #e6edf3;
    border: 1px solid #2f81f7;
    width: 12px;
    height: 12px;
    margin: 0 -6px;
    border-radius: 7px;
}
QSlider::handle:vertical:hover {
    background: #ffffff;
    border-color: #4a95f9;
}
QSlider::handle:vertical:pressed {
    background: #2f81f7;
    border-color: #2f81f7;
}
QCheckBox, QRadioButton {
    color: #e6edf3;
    spacing: 6px;
}
QProgressBar {
    background: #22272e;
    border: 1px solid #373e47;
    border-radius: 3px;
    text-align: center;
    color: #e6edf3;
    max-height: 14px;
}
QProgressBar::chunk {
    background: #2f81f7;
}
/* ---- 滚动条：细轨道 + 圆角悬浮手柄 ---- */
QScrollBar:vertical {
    background: transparent;
    width: 12px;
    margin: 0;
    border: none;
}
QScrollBar::handle:vertical {
    background: #484f58;
    border-radius: 4px;
    min-height: 32px;
    margin: 2px 3px;
}
QScrollBar::handle:vertical:hover {
    background: #6e7681;
}
QScrollBar::handle:vertical:pressed {
    background: #2f81f7;
}
QScrollBar:horizontal {
    background: transparent;
    height: 12px;
    margin: 0;
    border: none;
}
QScrollBar::handle:horizontal {
    background: #484f58;
    border-radius: 4px;
    min-width: 32px;
    margin: 3px 2px;
}
QScrollBar::handle:horizontal:hover {
    background: #6e7681;
}
QScrollBar::handle:horizontal:pressed {
    background: #2f81f7;
}
QScrollBar::add-line, QScrollBar::sub-line {
    width: 0;
    height: 0;
    border: none;
    background: none;
}
QScrollBar::add-page, QScrollBar::sub-page {
    background: none;
}
QAbstractScrollArea::corner {
    background: transparent;
}
QSplitter::handle {
    background: #30363d;
}
QGroupBox {
    color: #e6edf3;
    border: 1px solid #30363d;
    border-radius: 4px;
    margin-top: 12px;
    padding-top: 6px;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 8px;
    padding: 0 4px;
    color: #adbac7;
}
QTextEdit, QPlainTextEdit {
    background: #101419;
    color: #c9d1d9;
    border: 1px solid #30363d;
    font-family: Consolas, "Courier New", monospace;
    font-size: 11px;
}
QTabWidget::pane {
    border: 1px solid #30363d;
    background: #161b22;
}
QTabBar::tab {
    background: #21262d;
    color: #adbac7;
    padding: 5px 14px;
    border: 1px solid #30363d;
    border-bottom: none;
}
QTabBar::tab:selected {
    background: #161b22;
    color: #e6edf3;
}
QToolTip {
    background: #21262d;
    color: #e6edf3;
    border: 1px solid #444c56;
}
QFrame#Card {
    background: #1c2128;
    border: 1px solid #30363d;
    border-radius: 6px;
}
"""