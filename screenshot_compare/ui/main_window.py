"""主窗口：整合导入、列表、对比视图、ADB、导出与项目。"""
from __future__ import annotations

import os
import shutil
from collections import OrderedDict
from typing import List, Optional

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QToolBar,
    QWidget,
)

from ..config import (
    APP_NAME,
    APP_VERSION,
    PROJECT_EXT,
    SIZE_SCALE,
    SIZE_STRATEGY_LABELS,
    ProjectData,
    Settings,
    app_base_dir,
    load_project,
)
from ..constants import (
    DEFAULT_DELTA_E,
    DEFAULT_SSIM_FLOOR,
    DEFAULT_TOLERANCE,
    IMAGE_EXTS,
    MODE_CLASSIC,
    MODE_SMART,
)
from ..core.adb_client import AdbClient
from ..core.diff_engine import DiffParams, DiffResult
from ..core.image_loader import (
    ImagePair,
    build_pairs,
    copy_into_dir,
    find_unmatched_a,
    load_rgb,
    scan_images,
    unique_target_path,
)
from ..core.exporter import ExportItem, export_batch
from .adb_dialog import AdbShotDialog
from .compare_runner import CompareOutcome, CompareRunner
from .compare_workspace import CompareWorkspace
from .export_dialog import ExportDialog
from .pair_list import PairListPanel
from .settings_dialog import SettingsDialog

# 结果缓存预算：DiffResult 内含 aligned_b/mask/magnitude 三张全尺寸图。
# 按条数限流对小图过严、对大图过松，改为按估算像素内存控制：
# 4K(3840x2160) 单条约 42MB、1080p 单条约 12MB；预算 512MB。
# 另外始终保留至少 MIN_RESULT_CACHE 条，避免小图时只剩 1 条来回重算。
RESULT_CACHE_BUDGET_MB = 512
MIN_RESULT_CACHE = 8
IMAGE_CACHE_LIMIT = 12


def _result_bytes(res) -> int:
    """估算一条 DiffResult 持有的像素内存（aligned_b RGB + mask/magnitude L）。"""
    total = 0
    for img, channels in ((res.aligned_b, 3), (res.mask, 1), (res.magnitude, 1)):
        if img is None:
            continue
        try:
            w, h = img.size
        except (AttributeError, RuntimeError):
            continue
        total += w * h * channels
    return total


class _PrefetchSignals(QObject):
    """后台图片预取的信号载体（必须在主线程创建）。"""

    done = Signal(int, object, str)   # index, [(path, Image)], error


class _ScanSignals(QObject):
    """后台目录扫描的信号载体。"""

    done = Signal(object, object, object)   # items_a, items_b, prev_key


class _PrefetchTask(QRunnable):
    """后台解码一对 A/B 大图，避免阻塞主线程。"""

    def __init__(self, signals: _PrefetchSignals, index: int,
                 paths: List[str]) -> None:
        super().__init__()
        self.signals = signals
        self.index = index
        self.paths = paths

    def run(self) -> None:
        images = []
        try:
            for path in self.paths:
                images.append((path, load_rgb(path)))
        except Exception as exc:
            self._emit(images, f"{exc}")
            return
        self._emit(images, "")

    def _emit(self, images, error: str) -> None:
        try:
            self.signals.done.emit(self.index, images, error)
        except RuntimeError:   # 窗口已销毁
            pass


class _ScanTask(QRunnable):
    """后台扫描 A/B 目录，避免网络盘或大目录阻塞主线程。"""

    def __init__(self, signals: _ScanSignals, a_dir: str, b_dir: str,
                 prev_key) -> None:
        super().__init__()
        self.signals = signals
        self.a_dir = a_dir
        self.b_dir = b_dir
        self.prev_key = prev_key

    def run(self) -> None:
        try:
            items_a = scan_images(self.a_dir) if self.a_dir else []
            items_b = scan_images(self.b_dir) if self.b_dir else []
        except Exception:   # 目录消失/权限问题：当作空目录处理
            items_a, items_b = [], []
        try:
            self.signals.done.emit(items_a, items_b, self.prev_key)
        except RuntimeError:   # 窗口已销毁
            pass


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"{APP_NAME}  v{APP_VERSION}")
        self._apply_initial_geometry()

        self._settings = Settings()
        self._pairs: List[ImagePair] = []
        self._result_cache: "OrderedDict[int, DiffResult]" = OrderedDict()
        self._image_cache: "OrderedDict[tuple, object]" = OrderedDict()
        self._current_index = -1
        self._shown_pair_index = -1

        self._tolerance = self._load_tolerance()
        self._size_strategy = str(
            self._settings.value(Settings.KEY_SIZE_STRATEGY, SIZE_SCALE) or SIZE_SCALE)
        self._thumb_size = int(self._settings.value(Settings.KEY_THUMB_SIZE, 64) or 64)
        self._diff_color = (229, 72, 77)
        # 智能对比参数（持久化到 QSettings）
        # 旧版本默认算法是 classic，误报严重（大面积相同区域被标注）。
        # 一次性迁移：老配置里残留的 classic 升级为 smart 并写回，
        # 之后用户主动改回经典也不会再被覆盖。
        stored_mode = self._settings.value(Settings.KEY_ALGO_MODE, None)
        migrated = bool(self._settings.value(Settings.KEY_SMART_MIGRATED, False))
        if stored_mode is None:
            self._algo_mode = MODE_SMART
        else:
            self._algo_mode = str(stored_mode) or MODE_SMART
            if self._algo_mode == MODE_CLASSIC and not migrated:
                self._algo_mode = MODE_SMART
                self._settings.set(Settings.KEY_ALGO_MODE, MODE_SMART)
        if not migrated:
            self._settings.set(Settings.KEY_SMART_MIGRATED, True)
        try:
            self._delta_e = float(self._settings.value(Settings.KEY_DELTA_E, DEFAULT_DELTA_E))
        except (TypeError, ValueError):
            self._delta_e = DEFAULT_DELTA_E
        try:
            self._ssim_floor = float(
                self._settings.value(Settings.KEY_SSIM_FLOOR, DEFAULT_SSIM_FLOOR))
        except (TypeError, ValueError):
            self._ssim_floor = DEFAULT_SSIM_FLOOR
        self._auto_register = self._as_bool(
            self._settings.value(Settings.KEY_AUTO_REGISTER, True), True)
        self._ignore_noise = self._as_bool(
            self._settings.value(Settings.KEY_IGNORE_NOISE, True), True)
        self._edge_tolerance = self._as_bool(
            self._settings.value(Settings.KEY_EDGE_TOLERANCE, True), True)

        self._project = ProjectData(
            tolerance=self._tolerance,
            size_strategy=self._size_strategy,
        )
        self._project_path = ""
        self._project_dirty = False
        # 后台导出/ADB 检测的保活引用与私有线程池
        self._export_signals = None
        self._export_pool: Optional[QThreadPool] = None
        self._adb_signals = None
        # 图片异步预取：切配对时大图解码不阻塞主线程
        self._image_pool: Optional[QThreadPool] = None
        self._prefetch_signals = None
        self._prefetch_inflight: set = set()
        # 目录扫描专用池：不能与图片解码共用单线程池，否则扫描会挡住解码
        self._scan_pool: Optional[QThreadPool] = None
        self._scan_signals = None
        # 扫描进行中时用户点了「开始对比」，扫描结束后自动补跑
        self._scanning = False
        self._pending_compare: Optional[tuple] = None
        # 「移除组/删除文件」处理中：内部会 processEvents 让出事件循环，
        # 用户可能再次触发同一入口，用该标志阻止重入导致的重复删除。
        self._removing_group = False

        self._runner = CompareRunner(self)
        self._runner.one_done.connect(self._on_compare_one)
        self._runner.all_done.connect(self._on_compare_all)
        self._runner.progress.connect(self._on_compare_progress)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(350)
        self._debounce.timeout.connect(self._on_debounce_timeout)

        self._build_ui()
        self._build_menu()
        self._restore_last_session()

    def _apply_initial_geometry(self) -> None:
        """初始窗口距上边框 18px，水平居中。"""
        from PySide6.QtGui import QGuiApplication
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            self.resize(1200, 800)
            return
        avail = screen.availableGeometry()
        top_margin = 18
        width = max(900, int(avail.width() * 0.92))
        height = max(600, int(avail.height() * 0.92))
        # 不超过可用区域
        width = min(width, avail.width())
        height = min(height, avail.height() - top_margin)
        self.resize(width, height)
        self.move(
            avail.x() + (avail.width() - width) // 2,
            avail.y() + top_margin,
        )

    # ------------------------------------------------------------ UI

    def _build_ui(self) -> None:
        toolbar = QToolBar("主工具栏")
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        def _act(text: str, slot, tip: str = "") -> QPushButton:
            btn = QPushButton(text)
            if tip:
                btn.setToolTip(tip)
            btn.clicked.connect(slot)
            toolbar.addWidget(btn)
            return btn

        self._panel_toggle_btn = _act("◀ 收起组栏", self._toggle_pair_panel,
                                      "收起 / 展开左侧配对列表")
        self._panel_toggle_btn.setFixedWidth(96)
        toolbar.addSeparator()
        _act("导入 A 组", lambda: self._import_group("a"),
             "导入基准 / 设计稿：可选整个文件夹，或单个/多个图片文件（A 组）")
        _act("导入 B 组", lambda: self._import_group("b"),
             "导入实际 / 车机截图：可选整个文件夹，或单个/多个图片文件（B 组）")
        toolbar.addSeparator()
        self._adb_btn = _act("ADB 截图", self._open_adb_dialog, "连接车机截图，直接进入对比")
        toolbar.addSeparator()
        _act("开始对比", lambda: self.start_compare(full=True), "重新计算全部配对（Ctrl+R）")
        _act("导出", self._open_export, "批量导出差异图与报告（Ctrl+E）")
        toolbar.addSeparator()

        self._strategy_label = QLabel(f"  {SIZE_STRATEGY_LABELS.get(self._size_strategy, '')}")
        self._strategy_label.setStyleSheet("color: #768390;")
        toolbar.addWidget(self._strategy_label)

        self._algo_label = QLabel()
        self._algo_label.setStyleSheet("color: #768390;")
        toolbar.addWidget(self._algo_label)
        self._update_algo_label()

        toolbar.addSeparator()
        self._ignore_btn = QPushButton("框选忽略区域")
        self._ignore_btn.setCheckable(True)
        self._ignore_btn.toggled.connect(self._on_ignore_toggle)
        self._ignore_btn.setToolTip(
            "开启后，在图像上拖动左键框选忽略区域（仅对当前图片生效）；"
            "右键点击已有选区可取消")
        toolbar.addWidget(self._ignore_btn)

        toolbar.addSeparator()
        self._del_btn = _act("删除当前", self._delete_current_pair_files,
                             "删除当前选中配对的本地图片文件（Del）")
        self._del_btn.setObjectName("DangerButton")
        _act("删除组别", self._delete_group, "移除 A 组或 B 组目录（可选同时删除磁盘文件）")

        content = QWidget()
        content.setObjectName("ContentArea")
        layout = QHBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._pair_panel = PairListPanel()
        # 固定宽度，只能通过工具栏按钮收起 / 展开，不可拖动
        self._pair_panel.setFixedWidth(233)
        self._pair_panel.current_changed.connect(self._on_pair_selected)
        self._pair_panel.request_compare.connect(lambda: self.start_compare(full=False))
        self._workspace = CompareWorkspace()
        self._workspace.rect_selected.connect(self._on_rect_selected)
        self._workspace.cancel_requested.connect(self._on_cancel_ignore)
        self._workspace.files_dropped.connect(self._on_files_dropped)
        layout.addWidget(self._pair_panel)
        layout.addWidget(self._workspace, 1)
        self.setCentralWidget(content)

        status = self.statusBar()
        self._status_label = QLabel("就绪")
        status.addWidget(self._status_label, 1)
        self._progress = QProgressBar()
        self._progress.setFixedWidth(220)
        self._progress.setVisible(False)
        status.addPermanentWidget(self._progress)
        self._adb_status = QLabel("ADB: 未检测")
        status.addPermanentWidget(self._adb_status)

        self._pair_panel.set_thumb_size(self._thumb_size)
        QTimer.singleShot(500, self._detect_adb_async)

    def _build_menu(self) -> None:
        menubar = self.menuBar()
        file_menu = menubar.addMenu("文件")
        act_open = QAction("打开项目…", self)
        act_open.setShortcut(QKeySequence.Open)
        act_open.triggered.connect(self._open_project)
        file_menu.addAction(act_open)
        act_save = QAction("保存项目", self)
        act_save.setShortcut(QKeySequence.Save)
        act_save.triggered.connect(self._save_project)
        file_menu.addAction(act_save)
        act_save_as = QAction("另存项目…", self)
        act_save_as.triggered.connect(lambda: self._save_project(save_as=True))
        file_menu.addAction(act_save_as)
        file_menu.addSeparator()
        act_paste = QAction("粘贴剪贴板图片…", self)
        act_paste.triggered.connect(self.paste_image)
        file_menu.addAction(act_paste)
        file_menu.addSeparator()
        act_del = QAction("删除当前配对图片…", self)
        act_del.setShortcut(QKeySequence.Delete)
        act_del.triggered.connect(self._delete_current_pair_files)
        file_menu.addAction(act_del)
        # 快捷键只挂在配对列表控件上：焦点在搜索框等输入控件时，Delete
        # 必须只做文本编辑，绝不能触发「删除磁盘原图」这种破坏性操作。
        self._pair_panel.attach_list_action(act_del)
        act_del_group = QAction("删除组别…", self)
        act_del_group.triggered.connect(self._delete_group)
        file_menu.addAction(act_del_group)
        file_menu.addSeparator()
        act_reload = QAction("重新扫描目录", self)
        act_reload.setShortcut("F5")
        act_reload.triggered.connect(self._rescan)
        file_menu.addAction(act_reload)
        file_menu.addSeparator()
        act_quit = QAction("退出", self)
        act_quit.setShortcut(QKeySequence.Quit)
        act_quit.triggered.connect(self.close)
        file_menu.addAction(act_quit)

        diff_menu = menubar.addMenu("对比")
        act_run = QAction("开始对比", self)
        act_run.setShortcut("Ctrl+R")
        act_run.triggered.connect(lambda: self.start_compare(full=True))
        diff_menu.addAction(act_run)
        act_cur = QAction("重新对比当前", self)
        act_cur.setShortcut("Ctrl+D")
        act_cur.triggered.connect(self._recompare_current)
        diff_menu.addAction(act_cur)
        act_ignore = QAction("清空全局忽略区域", self)
        act_ignore.triggered.connect(self._clear_global_ignore)
        diff_menu.addAction(act_ignore)
        act_export = QAction("批量导出…", self)
        act_export.setShortcut("Ctrl+E")
        act_export.triggered.connect(self._open_export)
        diff_menu.addAction(act_export)

        settings_menu = menubar.addMenu("设置")
        act_settings = QAction("首选项…", self)
        act_settings.triggered.connect(self._open_settings)
        settings_menu.addAction(act_settings)

        help_menu = menubar.addMenu("帮助")
        act_shortcuts = QAction("快捷键说明", self)
        act_shortcuts.triggered.connect(self._show_shortcuts)
        help_menu.addAction(act_shortcuts)
        act_about = QAction("关于", self)
        act_about.triggered.connect(self._show_about)
        help_menu.addAction(act_about)

    # ------------------------------------------------------------ 会话恢复

    def _restore_last_session(self) -> None:
        last = str(self._settings.value(Settings.KEY_LAST_PROJECT, "") or "")
        if last and os.path.isfile(last):
            self._load_project_data(last, silent=True)
            return
        a_dir = self._settings.dir_value(Settings.KEY_LAST_A_DIR)
        b_dir = self._settings.dir_value(Settings.KEY_LAST_B_DIR)
        if a_dir or b_dir:
            if a_dir and os.path.isdir(a_dir):
                self._set_group_dir("a", a_dir)
            if b_dir and os.path.isdir(b_dir):
                self._set_group_dir("b", b_dir)
            self._rebuild_pairs()
            # 扫描是异步的，此刻 _pairs 必然为空；必须无条件调用，
            # 由 start_compare 在扫描期间登记 _pending_compare，
            # 扫描完成后自动开始对比。否则首启只会列出图片不出差异。
            self.start_compare(full=True, interactive=False)
            return
        # 便携式默认：软件目录下的 A / B，自动创建后用上
        app_a = self._ensure_app_subdir("A")
        app_b = self._ensure_app_subdir("B")
        if app_a:
            self._set_group_dir("a", app_a)
        if app_b:
            self._set_group_dir("b", app_b)
        self._rebuild_pairs()
        self.start_compare(full=True, interactive=False)

    # ------------------------------------------------------------ 导入

    def _build_import_menu(self, group: str) -> QMenu:
        """构造组导入菜单：文件夹 / 图片文件两种方式。"""
        label = "A 组（设计稿）" if group == "a" else "B 组（车机截图）"
        menu = QMenu(f"导入 {label}", self)
        act_dir = menu.addAction("导入文件夹…")
        act_dir.setData("dir")
        act_files = menu.addAction("导入图片文件…")
        act_files.setData("files")
        return menu

    def _import_group(self, group: str) -> None:
        """导入组图片：菜单里可选「导入文件夹」或「导入图片文件」。"""
        chosen = self._build_import_menu(group).exec(self.cursor().pos())
        if chosen is None:
            return
        if chosen.data() == "dir":
            self._import_group_dir(group)
        else:
            self._import_group_files(group)

    def _apply_group_dir(self, group: str, path: str) -> None:
        """把目录设为该组根目录并重新配对。"""
        self._set_group_dir(group, path)
        self._rebuild_pairs()
        self.start_compare(full=True)

    def _import_group_dir(self, group: str) -> None:
        start = self._start_dir_for(group)
        path = QFileDialog.getExistingDirectory(
            self, f"选择 {group.upper()} 组图片目录", start)
        if not path:
            return
        self._apply_group_dir(group, path)

    def _import_group_files(self, group: str) -> None:
        """导入图片文件到指定组。

        只选一张且当前有选中配对时，按该配对键命名填入这一侧（该侧已有
        图片也替换显示）；其余情况按原文件名复制进组目录。
        """
        key = Settings.KEY_LAST_A_DIR if group == "a" else Settings.KEY_LAST_B_DIR
        start = self._start_dir_for(group)
        patterns = " ".join(f"*{ext}" for ext in sorted(IMAGE_EXTS))
        paths, _ = QFileDialog.getOpenFileNames(
            self, f"选择 {group.upper()} 组图片文件", start,
            f"图片文件 ({patterns});;所有文件 (*)")
        if not paths:
            return
        dest = self._ensure_group_dir(group)
        if not dest:
            return

        pair = self._current_pair()
        if len(paths) == 1 and pair is not None:
            saved = self._import_into_pair(group, pair, paths[0], dest)
            if saved is None:
                return
            saved_list = [saved]
            msg = f"已填入当前配对 {group.upper()} 侧：{os.path.basename(saved)}"
        else:
            try:
                saved_list = copy_into_dir(paths, dest)
            except OSError as exc:
                QMessageBox.warning(self, "导入失败", f"复制文件失败：{exc}")
                return
            if not saved_list:
                QMessageBox.information(
                    self, "提示", "没有有效的图片文件（支持 png/jpg/jpeg/bmp/webp）。")
                return
            msg = f"已导入 {len(saved_list)} 张到 {group.upper()} 组：{os.path.basename(dest)}"

        self._settings.set(key, dest)
        self._project_dirty = True
        self._rebuild_pairs()
        self.start_compare(full=True)
        self._status_label.setText(msg)

    def _import_into_pair(self, group: str, pair: ImagePair, src: str,
                          dest: str) -> Optional[str]:
        """把图片按配对键命名后放入组目录，使重建后归入该配对。

        该侧已有同名图片时，先备份原名再覆盖为新图，保证选中配对立刻
        显示导入的图片，而不是列表里多出一条新条目。
        """
        ext = os.path.splitext(src)[1]
        if ext.lower() not in IMAGE_EXTS:
            QMessageBox.information(
                self, "提示", "不是有效的图片文件（支持 png/jpg/jpeg/bmp/webp）。")
            return None
        base = pair.key or pair.export_stem or "image"
        existing = pair.a if group == "a" else pair.b
        if existing is not None:
            # 已有该侧文件：重命名旧文件为隐藏备份（点前缀，扫描忽略），
            # 再写入新图占用同名位置
            old_ext = os.path.splitext(os.path.basename(existing.path))[1]
            backup_stem = os.path.splitext(os.path.basename(existing.path))[0]
            backup_dir = os.path.dirname(existing.path)
            backup = os.path.join(backup_dir, f".{backup_stem}_old{old_ext}")
            n = 1
            while os.path.exists(backup):
                backup = os.path.join(backup_dir, f".{backup_stem}_old_{n}{old_ext}")
                n += 1
            try:
                os.replace(existing.path, backup)
            except OSError as exc:
                QMessageBox.warning(self, "导入失败", f"替换旧文件失败：{exc}")
                return None
            target = os.path.join(os.path.dirname(existing.path), f"{base}{ext}")
            try:
                shutil.copy2(src, target)
            except OSError as exc:
                os.replace(backup, existing.path)
                QMessageBox.warning(self, "导入失败", f"复制文件失败：{exc}")
                return None
            return target
        target = unique_target_path(dest, base, ext)
        try:
            shutil.copy2(src, target)
        except OSError as exc:
            QMessageBox.warning(self, "导入失败", f"复制文件失败：{exc}")
            return None
        return target

    def _set_group_dir(self, group: str, path: str) -> None:
        if group == "a":
            self._project.a_dir = path
        else:
            self._project.b_dir = path
        self._project_dirty = True
        # 任一入口设置目录都立即持久化，保证重启后能恢复上一次的 A/B 组
        self._persist_dir_setting(group, path)

    def _persist_dir_setting(self, group: str, path: str) -> None:
        key = Settings.KEY_LAST_A_DIR if group == "a" else Settings.KEY_LAST_B_DIR
        self._settings.set(key, path if path and os.path.isdir(path) else "")

    def _ensure_app_subdir(self, name: str) -> str:
        """确保软件目录下存在指定子目录（如 A / B），返回其路径。

        便携式布局：图片与截图默认都放在软件旁边，方便整体拷贝。
        """
        path = os.path.join(app_base_dir(), name)
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            return ""
        return path if os.path.isdir(path) else ""

    def _start_dir_for(self, group: str) -> str:
        """选择目录/文件对话框的起始位置（便携式：跟随软件目录）。

        优先级：该组当前目录 → 软件目录下的 A / B（不存在则创建）
        → 软件目录。
        """
        own = self._group_dir(group)
        if own and os.path.isdir(own):
            return own
        expected = self._ensure_app_subdir(group.upper())
        if expected:
            return expected
        base = app_base_dir()
        return base if os.path.isdir(base) else os.path.expanduser("~")

    # ------------------------------------------------------------ 拖放导入

    def _group_dir(self, group: str) -> str:
        return self._project.a_dir if group == "a" else self._project.b_dir

    def _ensure_group_dir(self, group: str) -> str:
        """返回组目录；未设置时弹目录选择。取消返回空串。"""
        current = self._group_dir(group)
        if current and os.path.isdir(current):
            return current
        label = "A 组（设计稿）" if group == "a" else "B 组（车机截图）"
        path = QFileDialog.getExistingDirectory(
            self, f"选择 {label} 保存目录", self._start_dir_for(group))
        if not path:
            return ""
        self._set_group_dir(group, path)
        return path

    def _on_files_dropped(self, group: str, paths: List[str]) -> None:
        """把拖入的文件/文件夹放入指定组并重新配对。"""
        if not paths:
            return
        if group not in ("a", "b"):
            group = self._paste_target_group()
        # 拖入文件夹：直接设为该组目录
        dirs = [p for p in paths if os.path.isdir(p)]
        files = [p for p in paths if os.path.isfile(p)]
        if not files:
            if len(dirs) == 1:
                self._set_group_dir(group, dirs[0])
                self._rebuild_pairs()
                self.start_compare(full=True, interactive=False)
                return
            QMessageBox.information(self, "提示", "一次只能拖入一个文件夹，或直接拖入图片文件。")
            return
        if dirs:
            # 文件与文件夹混合拖入时，文件夹无法与文件同时导入，明确告知已忽略
            self._status_label.setText(
                f"已忽略 {len(dirs)} 个文件夹，仅导入图片文件。")
        dest = self._ensure_group_dir(group)
        if not dest:
            return

        # 单张图片 + 有选中配对：填入该配对目标侧，而不是新建一条孤立记录
        pair = self._current_pair()
        if len(files) == 1 and pair is not None:
            saved = self._import_into_pair(group, pair, files[0], dest)
            if saved is None:
                return
            self._rebuild_pairs()
            self.start_compare(full=True, interactive=False)
            self._status_label.setText(
                f"已填入当前配对 {group.upper()} 侧：{os.path.basename(saved)}")
            return

        try:
            saved = copy_into_dir(files, dest)
        except OSError as exc:
            QMessageBox.warning(self, "导入失败", f"复制文件失败：{exc}")
            return
        if not saved:
            QMessageBox.information(self, "提示", "没有有效的图片文件"
                                    f"（支持 {'/'.join(sorted(e.lstrip('.') for e in IMAGE_EXTS))}）。")
            return
        self._rebuild_pairs()
        self.start_compare(full=True, interactive=False)
        self._status_label.setText(
            f"已导入 {len(saved)} 张到 {group.upper()} 组：{os.path.basename(dest)}"
            + (f"（已忽略 {len(dirs)} 个文件夹）" if dirs else ""))

    def _paste_target_group(self) -> str:
        """决定粘贴到哪一组。

        优先级：鼠标所在显示区 > 当前配对缺失侧 > 已有组的对侧 > B。
        """
        hovered = self._workspace.hover_side()
        if hovered in ("a", "b"):
            return hovered
        pair = self._current_pair()
        if pair is not None:
            if pair.a is None:
                return "a"
            if pair.b is None:
                return "b"
            return "b"  # 配对完整时，默认更新实际截图（B）
        if not self._project.a_dir and self._project.b_dir:
            return "a"
        if self._project.a_dir and not self._project.b_dir:
            return "b"
        return "b"

    # ------------------------------------------------------------ 删除

    def _delete_current_pair_files(self) -> None:
        """删除当前选中配对在本地的图片文件（A 和 B 都存在时可选）。"""
        pair = self._current_pair()
        if pair is None:
            self._status_label.setText("没有选中的配对")
            return
        items = [("A", pair.a), ("B", pair.b)]
        existing = [(g, it) for g, it in items if it is not None and os.path.isfile(it.path)]
        if not existing:
            self._status_label.setText("当前配对没有可删除的本地文件")
            return
        names = "\n".join(f"{g} 组：{it.path}" for g, it in existing)
        answer = QMessageBox.question(
            self, "确认删除",
            f"将从磁盘删除以下 {len(existing)} 个文件，不可恢复：\n\n{names}\n\n是否继续？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        failed = []
        for _g, it in existing:
            try:
                os.remove(it.path)
            except OSError as exc:
                failed.append(f"{it.name}：{exc}")
        self._rebuild_pairs()
        if self._pairs:
            self.start_compare(full=True, interactive=False)
        if failed:
            QMessageBox.warning(self, "部分删除失败", "\n".join(failed))
        else:
            self._status_label.setText(f"已删除 {len(existing)} 个文件")

    def _delete_group(self) -> None:
        """清空 A 组或 B 组的目录设置（可选同时删除磁盘文件）。"""
        options = []
        if self._project.a_dir:
            options.append(("a", f"A 组：{self._project.a_dir}"))
        if self._project.b_dir:
            options.append(("b", f"B 组：{self._project.b_dir}"))
        if not options:
            self._status_label.setText("尚未导入任何组别")
            return
        menu = QMenu(self)
        acts = {}
        for group, label in options:
            acts[menu.addAction(f"移除 {label}")] = (group, False)
        menu.addSeparator()
        for group, label in options:
            acts[menu.addAction(f"移除并删除 {label} 中的图片")] = (group, True)
        chosen = menu.exec(self.cursor().pos())
        if chosen not in acts:
            return
        group, delete_files = acts[chosen]
        self._remove_group(group, delete_files)

    def _remove_group(self, group: str, delete_files: bool = False) -> None:
        """移除指定组别；delete_files 为真时同时删除该目录内的图片。

        递归扫描与逐张删除都是 IO；网络盘/上千文件时全程阻塞主线程。
        这里在确认后先给界面一个反馈，再分批处理并处理事件保持响应。
        """
        if self._removing_group:
            return
        self._removing_group = True
        try:
            self._remove_group_impl(group, delete_files)
        finally:
            self._removing_group = False

    def _remove_group_impl(self, group: str, delete_files: bool) -> None:
        path = self._group_dir(group)
        if delete_files and path:
            self._status_label.setText(f"正在扫描 {group.upper()} 组…")
            QApplication.processEvents()
            # scan_images 是递归扫描，必须让用户看到真实数量后再确认
            victims = scan_images(path) if os.path.isdir(path) else []
            if not victims:
                self._status_label.setText(f"{group.upper()} 组目录中没有可删除的图片")
            else:
                preview = "\n".join(it.path for it in victims[:8])
                more = f"\n… 共 {len(victims)} 张" if len(victims) > 8 else ""
                answer = QMessageBox.question(
                    self, "确认删除",
                    f"将递归删除 {group.upper()} 组目录内的 {len(victims)} 张图片：\n\n"
                    f"{preview}{more}\n\n目录：{path}\n此操作不可恢复，是否继续？",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer != QMessageBox.Yes:
                    return
                removed = 0
                failed = []
                for idx, item in enumerate(victims):
                    try:
                        os.remove(item.path)
                        removed += 1
                    except OSError as exc:
                        failed.append(f"{item.name}：{exc}")
                    # 每 50 张刷一次进度并让出事件循环，避免「未响应」
                    if idx % 50 == 49:
                        self._status_label.setText(
                            f"正在删除 {group.upper()} 组：{idx + 1}/{len(victims)}")
                        QApplication.processEvents()
                self._status_label.setText(f"已从 {group.upper()} 组删除 {removed} 张图片")
                if failed:
                    QMessageBox.warning(self, "部分删除失败", "\n".join(failed))
        if group == "a":
            self._project.a_dir = ""
            self._settings.set(Settings.KEY_LAST_A_DIR, "")
        else:
            self._project.b_dir = ""
            self._settings.set(Settings.KEY_LAST_B_DIR, "")
        self._project_dirty = True
        self._rebuild_pairs()
        if self._pairs:
            self.start_compare(full=True, interactive=False)

    def _paste_stem(self, group: str) -> Optional[str]:
        """确定粘贴文件的主名：配对中另一侧的文件名，否则弹输入框。"""
        pair = self._current_pair()
        other = None
        if pair is not None:
            other = pair.a if group == "b" else pair.b
        if other is not None:
            return other.stem
        from PySide6.QtWidgets import QInputDialog
        default = "paste"
        if pair is not None:
            # 用真实文件名主干，避免 display_name 里的 ⇄ / #N 后缀混入
            default = pair.export_stem or "paste"
        stem, ok = QInputDialog.getText(
            self, "粘贴为", "文件名（不含扩展名）：", text=default)
        if not ok:
            return None
        stem = stem.strip()
        return stem or None

    def paste_image(self) -> None:
        """把剪贴板中的图片保存到目标侧的当前配对，或建新配对。"""
        import re

        from .image_utils import qimage_to_pil

        mime = QApplication.clipboard().mimeData()
        if mime is None or not mime.hasImage():
            self._status_label.setText("剪贴板中没有图片")
            return
        qimg = QApplication.clipboard().image()
        if qimg.isNull():
            self._status_label.setText("剪贴板图片读取失败")
            return
        image = qimage_to_pil(qimg)

        group = self._paste_target_group()
        dest = self._ensure_group_dir(group)
        if not dest:
            return
        pair = self._current_pair()
        # 有选中配对时优先填入该配对的目标侧，避免额外生成孤立的 B 行
        if pair is not None:
            stem = pair.key or pair.export_stem or "image"
            stem = re.sub(r'[<>:"/\\|?*]', "_", os.path.basename(stem))
            target = self._paste_into_pair(group, pair, image, stem)
            if target is None:
                return
            self._rebuild_pairs()
            self.start_compare(full=True, interactive=False)
            self._status_label.setText(
                f"已粘贴到 {group.upper()} 组（当前配对）：{os.path.basename(target)}")
            return

        stem = self._paste_stem(group)
        if not stem:
            return
        stem = re.sub(r'[<>:"/\\|?*]', "_", os.path.basename(stem))
        if not stem:
            self._status_label.setText("文件名无效")
            return
        target = unique_target_path(dest, stem, ".png")
        try:
            image.save(target, "PNG")
        except Exception as exc:
            QMessageBox.warning(self, "粘贴失败", f"保存图片失败：{exc}")
            return
        if not os.path.isfile(target):
            QMessageBox.warning(self, "粘贴失败", "Qt 无法写入图片文件。")
            return
        self._rebuild_pairs()
        self.start_compare(full=True, interactive=False)
        self._status_label.setText(
            f"已粘贴到 {group.upper()} 组：{os.path.basename(target)}")

    def _paste_into_pair(self, group: str, pair: ImagePair, image,
                         stem: str) -> Optional[str]:
        """把剪贴板图片写入当前配对的目标侧（替换已有文件）。"""
        existing = pair.a if group == "a" else pair.b
        if existing is not None:
            old_ext = os.path.splitext(os.path.basename(existing.path))[1] or ".png"
            backup_dir = os.path.dirname(existing.path)
            backup_stem = os.path.splitext(os.path.basename(existing.path))[0]
            backup = os.path.join(backup_dir, f".{backup_stem}_old{old_ext}")
            n = 1
            while os.path.exists(backup):
                backup = os.path.join(backup_dir, f".{backup_stem}_old_{n}{old_ext}")
                n += 1
            try:
                os.replace(existing.path, backup)
            except OSError as exc:
                QMessageBox.warning(self, "粘贴失败", f"替换旧文件失败：{exc}")
                return None
            target = os.path.join(backup_dir, f"{stem}{old_ext}")
            fmt = "PNG" if old_ext.lower() == ".png" else old_ext.lstrip(".").upper()
            try:
                image.save(target, fmt)
            except Exception as exc:
                os.replace(backup, existing.path)
                QMessageBox.warning(self, "粘贴失败", f"保存图片失败：{exc}")
                return None
            if not os.path.isfile(target):
                os.replace(backup, existing.path)
                QMessageBox.warning(self, "粘贴失败", "图片未能写入磁盘。")
                return None
            return target

        dest = self._group_dir(group)
        target = unique_target_path(dest, stem, ".png")
        try:
            image.save(target, "PNG")
        except Exception as exc:
            QMessageBox.warning(self, "粘贴失败", f"保存图片失败：{exc}")
            return None
        if not os.path.isfile(target):
            QMessageBox.warning(self, "粘贴失败", "图片未能写入磁盘。")
            return None
        return target

    def _rebuild_pairs(self) -> None:
        """重新扫描 A/B 目录并重建配对列表。

        目录扫描（尤其网络盘/上千文件）是纯 IO，放后台执行；扫描期间
        显示状态提示，完成后回主线程重建列表，避免界面无响应。
        """
        self._runner.cancel()
        self._progress.setVisible(False)
        prev_pair = self._current_pair()
        prev_key = None
        if prev_pair is not None:
            prev_key = (prev_pair.a.stem if prev_pair.a else "",
                        prev_pair.b.stem if prev_pair.b else "",
                        prev_pair.index)
        a_dir = self._project.a_dir or ""
        b_dir = self._project.b_dir or ""
        if not a_dir and not b_dir:
            self._apply_scanned_pairs([], [], prev_key)
            return
        self._status_label.setText("正在扫描目录…")
        if self._scan_pool is None:
            self._scan_pool = QThreadPool(self)
            self._scan_pool.setMaxThreadCount(1)
        self._scan_signals = _ScanSignals(self)
        self._scan_signals.done.connect(
            lambda items_a, items_b, key: self._apply_scanned_pairs(
                items_a, items_b, key))
        self._scanning = True
        self._scan_pool.start(_ScanTask(self._scan_signals, a_dir, b_dir, prev_key))

    def _apply_scanned_pairs(self, items_a, items_b, prev_key) -> None:
        self._scanning = False
        # 扫描期间用户可能已点了「开始对比」：那一批是基于旧配对列表跑的，
        # 新列表落地后索引与路径的对应关系可能变化，结果必须整体作废。
        # 取消在跑批次并登记待重算，由本函数末尾统一重启，避免出现
        # 「对比跑完却一条结果都没有」的空状态。
        if self._runner.running:
            self._runner.cancel()
            if self._pending_compare is None:
                self._pending_compare = (True, False)
        self._pairs = build_pairs(items_a, items_b)
        self._result_cache.clear()
        self._image_cache.clear()
        self._current_index = -1
        self._shown_pair_index = -1
        # 先清空视图，再由列表自动选中首项触发渲染，避免渲染后被 clear 抹掉
        self._workspace.clear()
        self._pair_panel.set_pairs(self._pairs)

        restored = self._find_pair_index(prev_key) if prev_key else -1
        if restored >= 0:
            self._pair_panel.select_pair(restored)
            self._current_index = restored
        self.setWindowTitle(
            f"{APP_NAME}  v{APP_VERSION} — {len(self._pairs)} 对"
            + (f"  [{os.path.basename(self._project_path)}]" if self._project_path else "")
        )
        if not self._pairs:
            self._status_label.setText("未发现图片。请导入 A / B 组目录。")
            self._pending_compare = None
        else:
            self._status_label.setText("就绪")
            pending, self._pending_compare = self._pending_compare, None
            if pending is not None:
                full, interactive = pending
                self.start_compare(full=full, interactive=interactive)

    def _rescan(self) -> None:
        if not self._project.a_dir and not self._project.b_dir:
            return
        self._rebuild_pairs()
        self.start_compare(full=True)

    # ------------------------------------------------------------ 对比

    def _current_params(self) -> DiffParams:
        pair = self._current_pair()
        ignore = list(self._project.global_ignore)
        if pair is not None:
            ignore += self._project.per_image_ignore.get(pair.ignore_key(), [])
        return DiffParams(
            tolerance=self._tolerance,
            size_strategy=self._size_strategy,
            ignore_rects=ignore,
            diff_color=self._diff_color,
            **self._smart_params_kwargs(),
        )

    def start_compare(self, full: bool = True, interactive: bool = True) -> None:
        if not self._pairs:
            if self._scanning:
                # 目录扫描还在后台跑，此时 _pairs 必然为空。记录下来，
                # 扫描完成回调里自动启动，避免用户点了「开始对比」却
                # 只弹一句「请先导入目录」的错乱体验。
                self._pending_compare = (full, interactive)
                self._status_label.setText("正在扫描目录，完成后自动开始对比…")
                return
            if interactive:
                QMessageBox.information(self, "提示", "请先导入 A 组与 B 组图片目录。")
            return
        tasks = [
            (i, p, self._current_params_for(p))
            for i, p in enumerate(self._pairs) if p.is_comparable
        ]
        if not tasks:
            if interactive:
                QMessageBox.information(
                    self, "提示", "没有可对比的配对（需要 A、B 两组中文件名相同的图片）。")
            return
        if full:
            self._runner.invalidate_cache()
            self._result_cache.clear()
            self._pair_panel.clear_results()
        self._progress.setVisible(True)
        self._progress.setRange(0, len(tasks))
        self._progress.setValue(0)
        self._status_label.setText(f"正在对比 {len(tasks)} 对…")
        self._runner.start(tasks)

    def _current_global_params(self) -> DiffParams:
        return DiffParams(
            tolerance=self._tolerance,
            size_strategy=self._size_strategy,
            ignore_rects=list(self._project.global_ignore),
            diff_color=self._diff_color,
            **self._smart_params_kwargs(),
        )

    def _current_params_for(self, pair: ImagePair) -> DiffParams:
        ignore = list(self._project.global_ignore)
        ignore += self._project.per_image_ignore.get(pair.ignore_key(), [])
        return DiffParams(
            tolerance=self._tolerance,
            size_strategy=self._size_strategy,
            ignore_rects=ignore,
            diff_color=self._diff_color,
            **self._smart_params_kwargs(),
        )

    def _on_compare_progress(self, done: int, total: int, _name: str) -> None:
        self._progress.setMaximum(total)
        self._progress.setValue(done)

    def _on_compare_one(self, outcome: CompareOutcome) -> None:
        idx = outcome.pair_index
        if not (0 <= idx < len(self._pairs)):
            return
        # 配对列表可能在计算期间被重建（增删文件/改目录），索引会指向
        # 另一对图。用路径快照确认结果仍属于当前这一对，否则丢弃。
        pair = self._pairs[idx]
        current_paths = (
            pair.a.path if pair.a else "", pair.b.path if pair.b else "")
        if outcome.pair_paths != current_paths:
            return
        self._result_cache[idx] = outcome.result
        self._result_cache.move_to_end(idx)
        self._trim_result_cache()
        self._pair_panel.set_result(idx, outcome.result, outcome.error)
        if idx == self._current_index:
            self._show_pair(idx)

    def _trim_result_cache(self) -> None:
        """按估算内存预算做 LRU 裁剪结果缓存。

        结果里带 aligned_b/mask/magnitude 三张大图（RGB + 2 张 L），按像素
        估算占用；超预算时淘汰最久未用的那一条，避免百对 4K 图把内存吃满。
        淘汰前显式释放大图，否则要等引用计数归零才回收，峰值内存会翻倍。

        三条保护：
        - 正在显示的那一条不释放（工作区可能仍持有其引用）；
        - 至少保留 MIN_RESULT_CACHE 条（小图时避免只剩 1 条反复重算）；
        - 导出期间整体暂停淘汰：导出线程正在使用这些 DiffResult，
          主线程释放会与 ensure_aligned_b 的锁竞争，读到半释放状态。
        """
        if self._export_signals is not None:
            return
        budget = RESULT_CACHE_BUDGET_MB * 1024 * 1024
        used = sum(_result_bytes(r) for r in self._result_cache.values() if r)
        while (len(self._result_cache) > MIN_RESULT_CACHE and used > budget):
            evicted_key, evicted = self._result_cache.popitem(last=False)
            if evicted is None:
                continue
            if evicted_key == self._current_index:
                # 当前显示项：挪回队尾让它成为最新，避免反复被选中淘汰
                self._result_cache[evicted_key] = evicted
                self._result_cache.move_to_end(evicted_key)
                continue
            used -= _result_bytes(evicted)
            evicted.release_images()

    def _on_compare_all(self, done: int, total: int) -> None:
        self._progress.setVisible(False)
        # 只统计当前仍在列表中的配对：批次运行期间若增删过文件，
        # 缓存里可能残留已删除项，直接数缓存会虚高。
        diffs = 0
        for i in range(len(self._pairs)):
            r = self._result_cache.get(i)
            if r is not None and (r.has_diff or r.status == "mismatch"):
                diffs += 1
        n = max(len(self._pairs), done)
        self._status_label.setText(f"对比完成：{n} 对，差异 {diffs} 张")

    def _recompare_current(self) -> None:
        """重算当前配对。

        必须走后台 runner：compute_diff 在 4K 图上可达数秒（含 LANCZOS 对齐
        与自动配准），主线程同步执行会让整个窗口冻结到无响应。
        结果通过 _on_compare_one 回到主线程，与批量对比走同一条路径。
        """
        if self._current_index < 0:
            return
        pair = self._current_pair()
        if pair is None or not pair.is_comparable:
            return
        idx = self._current_index
        self._status_label.setText(f"正在重算：{pair.display_name}")
        self._progress.setVisible(False)
        # 缓存键含 mtime + 参数签名；显式重算时用户意图就是「无视缓存重算」，
        # 先失效整批缓存，避免命中上次的结果直接返回。
        self._runner.invalidate_cache()
        self._runner.start([(idx, pair, self._current_params_for(pair))])

    # ------------------------------------------------------------ 当前配对

    def _current_pair(self) -> Optional[ImagePair]:
        if 0 <= self._current_index < len(self._pairs):
            return self._pairs[self._current_index]
        return None

    def _find_pair_index(self, key) -> int:
        """按 (a.stem, b.stem, index) 身份在重建后的列表中找到同一配对。"""
        for i, p in enumerate(self._pairs):
            cur = (p.a.stem if p.a else "", p.b.stem if p.b else "", p.index)
            if cur == key:
                return i
        return -1

    def _toggle_pair_panel(self) -> None:
        """收起 / 展开左侧配对列表，收起后把宽度全部让给对比区。"""
        if self._pair_panel.isVisible():
            self._pair_panel.setVisible(False)
            self._panel_toggle_btn.setText("▶ 展开组栏")
        else:
            self._pair_panel.setVisible(True)
            self._panel_toggle_btn.setText("◀ 收起组栏")

    def _on_pair_selected(self, index: int) -> None:
        self._current_index = index
        self._show_pair(index)

    def _show_pair(self, index: int) -> None:
        pair = self._pairs[index] if 0 <= index < len(self._pairs) else None
        if pair is None:
            self._workspace.clear()
            return
        # 切换配对时重置缩放，保证每组的查看状态相互独立
        switched = index != self._shown_pair_index
        self._shown_pair_index = index
        if not pair.is_comparable:
            self._show_single_side(pair, reset_zoom=switched)
            return
        # 缓存未命中时不要在主线程解码 4K 大图（每张 200ms~1s，连续切图
        # 会明显卡顿）。这里先取缓存，命中就同步显示；否则异步加载。
        if not self._both_cached(pair):
            self._status_label.setText(f"正在加载：{pair.display_name}")
            self._workspace.show_loading(pair.display_name)
            self._request_prefetch(index)
            return
        self._render_pair(index, pair, switched)

    def _both_cached(self, pair: ImagePair) -> bool:
        return all(self._image_cache_has(item.path)
                   for item in (pair.a, pair.b) if item is not None)

    def _image_cache_has(self, path: str) -> bool:
        try:
            key = (path, os.path.getmtime(path))
        except OSError:
            return False
        return key in self._image_cache

    def _request_prefetch(self, index: int) -> None:
        """后台解码该配对的 A/B 大图，完成后回主线程重绘。"""
        if index in self._prefetch_inflight:
            return
        pair = self._pairs[index] if 0 <= index < len(self._pairs) else None
        if pair is None:
            return
        paths = [item.path for item in (pair.a, pair.b) if item is not None]
        self._prefetch_inflight.add(index)

        if self._image_pool is None:
            self._image_pool = QThreadPool(self)
            self._image_pool.setMaxThreadCount(1)
        if self._prefetch_signals is None:
            self._prefetch_signals = _PrefetchSignals(self)
            self._prefetch_signals.done.connect(self._on_prefetch_done)
        signals = self._prefetch_signals
        self._image_pool.start(_PrefetchTask(signals, index, paths))

    def _on_prefetch_done(self, index: int, images, error: str) -> None:
        self._prefetch_inflight.discard(index)
        if error:
            self._pair_panel.set_result(index, None, f"加载失败：{error}")
            if index == self._current_index:
                self._workspace.show_pair(None, None, None, error=f"加载失败：{error}")
            return
        # 回主线程写缓存（OrderedDict 不应在 worker 中改）
        for path, img in images:
            try:
                key = (path, os.path.getmtime(path))
            except OSError:
                continue
            if len(self._image_cache) >= IMAGE_CACHE_LIMIT:
                self._image_cache.popitem(last=False)
            self._image_cache[key] = img
            self._image_cache.move_to_end(key)
        # 用户可能已经切到别的配对了，只有仍指向该配对时才重绘
        if index == self._current_index and 0 <= index < len(self._pairs):
            self._render_pair(index, self._pairs[index], True)
            self._status_label.setText("就绪")

    def _render_pair(self, index: int, pair: ImagePair, switched: bool) -> None:
        result = self._result_cache.get(index)
        try:
            img_a = self._load_cached(pair.a.path)
        except Exception as exc:
            self._workspace.show_pair(None, None, None, error=f"读取 A 图失败：{exc}")
            return
        img_b_raw = None
        try:
            img_b_raw = self._load_cached(pair.b.path)
        except Exception as exc:
            self._workspace.show_pair(img_a, None, None, error=f"读取 B 图失败：{exc}")
            return
        if result is not None:
            aligned = result.ensure_aligned_b()
            img_b = aligned if aligned is not None else img_b_raw
        else:
            img_b = img_b_raw
        self._workspace.set_params(self._current_params_for(pair))
        self._workspace.set_ignore_rects(self._ignore_rects_for(pair))
        error = self._pair_panel.error_of(index)
        self._workspace.show_pair(img_a, img_b, result, error=error,
                                  reset_zoom=switched, img_b_raw=img_b_raw)

    def _load_cached(self, path: str):
        """按路径+修改时间缓存已解码图像，避免切换配对时重复解码大图。

        用 OrderedDict 实现 LRU：命中时移到末尾，超限时淘汰最久未用的
        单条（而不是清空全部），保证左右键连续浏览时缓存持续有效。
        """
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return load_rgb(path)
        key = (path, mtime)
        cached = self._image_cache.get(key)
        if cached is not None:
            self._image_cache.move_to_end(key)
            return cached
        img = load_rgb(path)
        if len(self._image_cache) >= IMAGE_CACHE_LIMIT:
            # 仅淘汰最久未使用的一条，保留其余热数据
            self._image_cache.popitem(last=False)
        self._image_cache[key] = img
        return img

    def _show_single_side(self, pair: ImagePair, reset_zoom: bool = False) -> None:
        """显示单侧图像：按实际存在的一侧放置，避免 B 图被显示在 A 视图。"""
        item = pair.a or pair.b
        try:
            img = self._load_cached(item.path) if item else None
        except Exception:
            img = None
        self._workspace.set_params(self._current_params_for(pair))
        self._workspace.set_ignore_rects(self._ignore_rects_for(pair))
        if pair.a is not None:
            self._workspace.show_pair(img, None, None,
                                      error="该配对缺少 B 组文件（实际截图）",
                                      reset_zoom=reset_zoom)
        elif pair.b is not None:
            self._workspace.show_pair(None, img, None,
                                      error="该配对缺少 A 组文件（设计稿）",
                                      reset_zoom=reset_zoom, img_b_raw=img)
        else:
            self._workspace.show_pair(None, None, None,
                                      error="该配对缺少 A 或 B 组文件",
                                      reset_zoom=reset_zoom)

    def _ignore_rects_for(self, pair: Optional[ImagePair]) -> List:
        rects = list(self._project.global_ignore)
        if pair is not None:
            rects += self._project.per_image_ignore.get(pair.ignore_key(), [])
        return rects

    # ------------------------------------------------------------ 参数变化

    @staticmethod
    def _as_bool(raw: object, default: bool) -> bool:
        """QSettings 取出的布尔值可能是 str/int，统一规范化。"""
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            return raw.strip().lower() in ("1", "true", "yes", "on")
        if isinstance(raw, (int, float)):
            return bool(raw)
        return default

    def _smart_params_kwargs(self) -> dict:
        """智能对比相关参数，供各 DiffParams 构造点复用。"""
        return dict(
            algo_mode=self._algo_mode,
            delta_e=self._delta_e,
            ssim_floor=self._ssim_floor,
            auto_register=self._auto_register,
            ignore_noise=self._ignore_noise,
            edge_tolerance=self._edge_tolerance,
        )

    def _load_tolerance(self) -> int:
        """容差每次启动固定回到默认值 5，不做持久化。

        历史上容差会被写进注册表，任何一次误设都会永久“记住”，
        导致打开软件就看到 100 / 64 之类的残留值。容差属于会话内
        临时参数，正常应在每次打开时回到基准值。
        """
        return DEFAULT_TOLERANCE

    def _on_tolerance_changed(self, value: int) -> None:
        self._tolerance = value
        self._project.tolerance = value
        self._project_dirty = True
        # 容差不做持久化：仅本次会话生效，重开软件回到默认 5
        self._debounce.start()

    def _on_debounce_timeout(self) -> None:
        # 容差是全局参数，变更后全批结果都已失效，必须整体重算。
        # 无配对时没有可算的目标，直接什么都不做。
        if self._pairs:
            self.start_compare(full=True)

    def _on_ignore_toggle(self, checked: bool) -> None:
        self._workspace.set_selection_allowed(checked)
        self._status_label.setText(
            "左键拖动框选忽略区域（仅当前图片）；右键点击选区可取消" if checked else "就绪")

    def _on_rect_selected(self, rect) -> None:
        """框选完成：直接作为「仅本图」忽略区域生效，不弹菜单。"""
        pair = self._current_pair()
        if pair is None:
            return
        self._project.per_image_ignore.setdefault(pair.ignore_key(), []).append(rect)
        self._project_dirty = True
        self._workspace.set_ignore_rects(self._ignore_rects_for(pair))
        self._status_label.setText("已添加忽略区域，正在重新对比…")
        self._recompare_current()

    def _on_cancel_ignore(self, rect) -> None:
        """右键点中已有忽略区域：弹出轻量菜单，选中「取消该框选」后移除。"""
        pair = self._current_pair()
        if pair is None:
            return
        key = pair.ignore_key()
        existing = self._project.per_image_ignore.get(key, [])
        if not any(tuple(r) == tuple(rect) for r in existing):
            return
        menu = QMenu(self)
        act_remove = menu.addAction("取消该框选")
        menu.addAction("关闭")
        chosen = menu.exec(self.cursor().pos())
        if chosen is not act_remove:
            return
        # 菜单自带事件循环，期间可能切换配对，重读
        pair = self._current_pair()
        if pair is None:
            return
        key = pair.ignore_key()
        rects = self._project.per_image_ignore.get(key, [])
        for i, r in enumerate(rects):
            if tuple(r) == tuple(rect):
                rects.pop(i)
                break
        else:
            return
        if not rects:
            self._project.per_image_ignore.pop(key, None)
        self._project_dirty = True
        self._workspace.set_ignore_rects(self._ignore_rects_for(pair))
        self._status_label.setText("已移除忽略区域，正在重新对比…")
        self._recompare_current()

    def _clear_global_ignore(self) -> None:
        if not self._project.global_ignore:
            return
        answer = QMessageBox.question(
            self, "确认", f"清空全部 {len(self._project.global_ignore)} 个全局忽略区域？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        self._project.global_ignore.clear()
        self._project_dirty = True
        pair = self._current_pair()
        self._workspace.set_ignore_rects(self._ignore_rects_for(pair))
        self.start_compare(full=True)

    # ------------------------------------------------------------ ADB

    def _detect_adb_async(self) -> None:
        from PySide6.QtCore import QObject as _QObj, QRunnable, QThreadPool

        client = AdbClient(self._settings.adb_path)

        class _Signals(_QObj):
            done = Signal(object)

        signals = _Signals(self)

        class _Task(QRunnable):
            def run(self_inner) -> None:
                try:
                    payload = [d for d in client.devices() if d.online]
                except Exception:
                    payload = None
                # 窗口可能已关闭销毁，此时 emit 会抛 RuntimeError
                try:
                    signals.done.emit(payload)
                except RuntimeError:
                    pass

        signals.done.connect(self._on_adb_detected)
        self._adb_signals = signals  # 保活，避免事件循环外被回收
        QThreadPool.globalInstance().start(_Task())

    def _on_adb_detected(self, devices) -> None:
        if devices is None:
            self._adb_status.setText("ADB: 不可用")
            self._adb_status.setStyleSheet("color: #d29922;")
            return
        online = [d for d in devices if d.online]
        if online:
            self._adb_status.setText(f"ADB: {online[0].label}")
            self._adb_status.setStyleSheet("color: #2ea043;")
        else:
            self._adb_status.setText("ADB: 无设备")
            self._adb_status.setStyleSheet("color: #768390;")

    def _default_adb_save_dir(self) -> str:
        """ADB 截图的默认保存目录（便携式：跟随软件目录）。

        顺序：B 组当前目录 → 上次 B 目录 → 软件目录下的 B（不存在则创建）
        → A 组同级 B → 软件目录本身。
        """
        if self._project.b_dir and os.path.isdir(self._project.b_dir):
            return self._project.b_dir
        last = self._settings.dir_value(Settings.KEY_LAST_B_DIR)
        if last:
            return last
        app_b = self._ensure_app_subdir("B")
        if app_b:
            return app_b
        if self._project.a_dir:
            a_dir = os.path.normpath(self._project.a_dir)
            if os.path.basename(a_dir).lower() == "a":
                sibling = os.path.join(os.path.dirname(a_dir), "B")
                if os.path.isdir(sibling):
                    return sibling
                return os.path.dirname(a_dir)
            return os.path.dirname(a_dir)
        base = app_base_dir()
        return base if os.path.isdir(base) else os.path.expanduser("~")

    def _open_adb_dialog(self) -> None:
        """ADB 截图：截图结果恒存入 B 组（实际截图）。

        始终直接打开 ADB 对话框；保存目录给出推断的默认值，可在对话框内
        修改。保存成功后回填为 B 组目录，不会先弹系统目录选择框。
        """
        save_dir = self._default_adb_save_dir()
        targets = find_unmatched_a(self._pairs)
        # 默认文件名：A 优先（设计稿名），只有 B 的配对用 B 的文件名（便于重拍覆盖）
        default_target = ""
        pair = self._current_pair()
        if pair is not None:
            anchor = pair.a or pair.b
            if anchor is not None:
                default_target = anchor.name
                if all(os.path.basename(t.path) != anchor.name for t in targets):
                    targets.insert(0, anchor)
        dialog = AdbShotDialog(
            adb_path=self._settings.adb_path,
            save_dir=save_dir,
            targets=targets,
            parent=self,
            default_target=default_target,
        )
        dialog.exec()
        if dialog.saved_paths:
            used_dir = dialog.save_dir()
            # 截图实际保存的目录优先作为 B 组目录（反映用户真实选择）
            if used_dir and os.path.isdir(used_dir):
                self._set_group_dir("b", used_dir)
            self._project_dirty = True
            count = len(dialog.saved_paths)
            self._rebuild_pairs()
            self.start_compare(full=True)
            self._status_label.setText(f"已保存 {count} 张 ADB 截图并重新对比")

    # ------------------------------------------------------------ 导出

    def _open_export(self) -> None:
        # 导出进行中禁止再次启动：两个批次会并发写同一个 progress/状态栏，
        # 并且旧的 signals 对象会被替换掉，导致完成回调错乱。
        if self._export_signals is not None:
            QMessageBox.information(self, "提示", "当前正在导出，请等待完成。")
            return
        if not self._pairs:
            QMessageBox.information(self, "提示", "没有可导出的内容。")
            return
        default_dir = self._settings.dir_value(Settings.KEY_EXPORT_DIR)
        if not default_dir:
            base = self._project.b_dir or self._project.a_dir
            default_dir = os.path.join(base, "diff_export") if base else os.getcwd()
        dialog = ExportDialog(default_dir, len(self._pairs),
                              only_diff_default=self._project.export_only_diff, parent=self)
        if dialog.exec() != QDialog.Accepted:
            return
        out_dir = dialog.output_dir()
        self._settings.set(Settings.KEY_EXPORT_DIR, out_dir)
        options = dialog.options()
        self._project.export_only_diff = options.only_diff
        self._project_dirty = True

        # 每个配对必须用各自的参数（尤其 per-image 忽略区域），否则导出的
        # 差异图会与界面显示不一致。参数在主线程一次性算好，避免后台线程
        # 触碰 UI 状态。
        per_pair_params = {idx: self._current_params_for(pair)
                           for idx, pair in enumerate(self._pairs)}
        # 整批回退参数同样在主线程算好，后台线程不得触碰 UI 状态
        fallback_params = self._current_global_params()
        # 只收集路径与已有结果，图片在后台线程序按需加载，避免阻塞 UI
        specs = []
        for idx, pair in enumerate(self._pairs):
            res = self._result_cache.get(idx)
            status = res.status if res is not None else pair.status
            specs.append((pair.display_name, status, res, pair, pair.export_stem,
                          per_pair_params[idx]))

        self._progress.setVisible(True)
        self._progress.setRange(0, max(1, len(specs)))
        self._progress.setValue(0)

        from PySide6.QtCore import QObject, QThreadPool, QRunnable, Signal

        class _ExportSignals(QObject):
            progress_signal = Signal(int, int, str)
            done_signal = Signal(object)
            fail_signal = Signal(str)

        class _ExportTask(QRunnable):
            def __init__(self_inner, signals) -> None:
                super().__init__()
                self_inner.signals = signals

            def run(self_inner) -> None:
                try:
                    from concurrent.futures import ThreadPoolExecutor

                    def _load_one(spec):
                        name, status, res, pair, export_stem, pair_params = spec
                        img_a = img_b = None
                        if pair.a is not None:
                            try:
                                img_a = load_rgb(pair.a.path)
                            except Exception:
                                pass
                        if pair.b is not None:
                            try:
                                # 优先复用对比时已对齐的 B 图；已释放时
                                # ensure_aligned_b 会从 B 原图重建
                                img_b = (res.ensure_aligned_b()
                                         if res is not None else None)
                                if img_b is None:
                                    img_b = load_rgb(pair.b.path)
                            except Exception:
                                pass
                        return ExportItem(name=name, status=status,
                                          result=res, image_a=img_a, image_b=img_b,
                                          stem=export_stem, params=pair_params)

                    # 图片解码是 IO+CPU 密集，逐张串行加载会让导出线程整段阻塞；
                    # PIL 解码期间会释放 GIL，多线程并行预取能明显缩短总耗时。
                    workers = max(2, min(4, (os.cpu_count() or 4) // 2))
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        items = list(pool.map(_load_one, specs))
                    summary = export_batch(
                        items, out_dir, options, fallback_params,
                        progress=lambda d, t, n: self_inner.signals.progress_signal.emit(d, t, n),
                    )
                    self_inner.signals.done_signal.emit(summary)
                except Exception as exc:
                    self_inner.signals.fail_signal.emit(str(exc))

        signals = _ExportSignals(self)
        signals.progress_signal.connect(
            lambda d, t, _n: (self._progress.setMaximum(t), self._progress.setValue(d)))
        signals.done_signal.connect(self._on_export_done)
        signals.fail_signal.connect(self._on_export_failed)
        self._export_signals = signals  # 保活
        # 用私有线程池而非全局池：关闭窗口时能等待导出收尾，
        # 避免任务在 MainWindow 销毁后仍 emit 到已销毁的 QObject。
        if self._export_pool is None:
            self._export_pool = QThreadPool(self)
            self._export_pool.setMaxThreadCount(1)
        self._export_pool.start(_ExportTask(signals))

    def _on_export_done(self, summary) -> None:
        self._export_signals = None   # 解除「导出中」标记，允许下次导出
        try:
            self._progress.setVisible(False)
            self._status_label.setText(f"导出完成：{summary.total} 个文件")
            msg = f"导出完成\n\n生成文件：{summary.total} 个\n跳过：{len(summary.skipped)} 项"
            if summary.failed:
                msg += f"\n失败：{len(summary.failed)} 项\n" + "\n".join(summary.failed[:5])
            QMessageBox.information(self, "导出", msg)
        except RuntimeError:
            # 窗口已销毁时的迟到回调，忽略
            pass

    def _on_export_failed(self, msg: str) -> None:
        self._export_signals = None
        try:
            self._progress.setVisible(False)
            QMessageBox.critical(self, "导出失败", msg)
        except RuntimeError:
            pass

    # ------------------------------------------------------------ 项目

    def _sync_project_from_ui(self) -> None:
        self._project.tolerance = self._tolerance
        self._project.size_strategy = self._size_strategy

    def _open_project(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "打开项目", self._project_path or "", f"对比项目 (*.{PROJECT_EXT});;所有文件 (*)")
        if not path:
            return
        self._load_project_data(path)

    def _load_project_data(self, path: str, silent: bool = False) -> None:
        data = load_project(path)
        if data is None:
            if not silent:
                QMessageBox.warning(self, "错误", "项目文件无法读取或已损坏。")
            return
        self._project = data
        self._project_path = path
        self._project_dirty = False
        self._tolerance = data.tolerance
        self._size_strategy = data.size_strategy
        self._strategy_label.setText(f"  {SIZE_STRATEGY_LABELS.get(self._size_strategy, '')}")
        self._settings.set(Settings.KEY_LAST_PROJECT, path)
        if data.a_dir:
            self._settings.set(Settings.KEY_LAST_A_DIR, data.a_dir)
        if data.b_dir:
            self._settings.set(Settings.KEY_LAST_B_DIR, data.b_dir)
        self._rebuild_pairs()
        # 扫描异步执行，_pairs 此刻为空；无条件调用让 start_compare
        # 登记待启动，扫描完成后自动对比。
        self.start_compare(full=True, interactive=not silent)

    def _save_project(self, save_as: bool = False) -> None:
        self._sync_project_from_ui()
        path = self._project_path
        if save_as or not path:
            path, _ = QFileDialog.getSaveFileName(
                self, "保存项目", path or f"对比项目.{PROJECT_EXT}",
                f"对比项目 (*.{PROJECT_EXT})")
            if not path:
                return
            if not path.lower().endswith("." + PROJECT_EXT):
                path += "." + PROJECT_EXT
        try:
            self._project.save(path)
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self, "保存失败", str(exc))
            return
        self._project_path = path
        self._project_dirty = False
        self._settings.set(Settings.KEY_LAST_PROJECT, path)
        self._status_label.setText(f"项目已保存：{path}")
        # 保存只写盘：容差/策略已在 UI 变更时立即生效并重算过，这里
        # 再全量重算只会让保存按钮卡住并白烧 CPU（大目录下尤其明显）。

    # ------------------------------------------------------------ 设置 / 帮助

    def _open_settings(self) -> None:
        dialog = SettingsDialog(
            adb_path=self._settings.adb_path,
            tolerance=self._tolerance,
            size_strategy=self._size_strategy,
            thumb_size=self._thumb_size,
            algo_mode=self._algo_mode,
            delta_e=self._delta_e,
            ssim_floor=self._ssim_floor,
            auto_register=self._auto_register,
            ignore_noise=self._ignore_noise,
            edge_tolerance=self._edge_tolerance,
            parent=self,
        )
        if dialog.exec() != QDialog.Accepted:
            return
        values = dialog.values()
        self._settings.adb_path = values["adb_path"]
        self._tolerance = values["tolerance"]
        self._size_strategy = values["size_strategy"]
        # 容差不持久化，仅本次会话生效
        self._settings.set(Settings.KEY_SIZE_STRATEGY, self._size_strategy)

        # 智能对比参数（持久化，属于稳定偏好）
        self._algo_mode = values["algo_mode"]
        self._delta_e = float(values["delta_e"])
        self._ssim_floor = float(values["ssim_floor"])
        self._auto_register = bool(values["auto_register"])
        self._ignore_noise = bool(values["ignore_noise"])
        self._edge_tolerance = bool(values["edge_tolerance"])
        self._settings.set(Settings.KEY_ALGO_MODE, self._algo_mode)
        self._settings.set(Settings.KEY_DELTA_E, self._delta_e)
        self._settings.set(Settings.KEY_SSIM_FLOOR, self._ssim_floor)
        self._settings.set(Settings.KEY_AUTO_REGISTER, self._auto_register)
        self._settings.set(Settings.KEY_IGNORE_NOISE, self._ignore_noise)
        self._settings.set(Settings.KEY_EDGE_TOLERANCE, self._edge_tolerance)

        self._project_dirty = True
        self._strategy_label.setText(f"  {SIZE_STRATEGY_LABELS.get(self._size_strategy, '')}")
        self._update_algo_label()
        if values["thumb_size"] != self._thumb_size:
            self._thumb_size = values["thumb_size"]
            self._settings.set(Settings.KEY_THUMB_SIZE, self._thumb_size)
            self._pair_panel.set_thumb_size(self._thumb_size)
        if self._pairs:
            self.start_compare(full=True)

    def _update_algo_label(self) -> None:
        """工具栏显示当前对比算法模式。"""
        from ..constants import ALGO_MODE_LABELS
        label = ALGO_MODE_LABELS.get(self._algo_mode, "")
        self._algo_label.setText(f"  算法：{label}")

    def _show_shortcuts(self) -> None:
        QMessageBox.information(
            self, "快捷键",
            "← / →      切换配对\n"
            "F           适应窗口\n"
            "1           原始尺寸 100%\n"
            "双击左键    适应窗口\n"
            "滚轮        以鼠标为中心缩放\n"
            "左键拖动    框选忽略区域（需开启“框选忽略区域”，仅对当前图生效）\n"
            "中键拖动    平移（放大后可拖动查看）\n"
            "右键点击    取消已有的忽略区域（需开启框选）\n"
            "Ctrl+R      重新对比全部\n"
            "Ctrl+D      重新对比当前\n"
            "Ctrl+E      批量导出\n"
            "F5          重新扫描目录"
        )

    def _show_about(self) -> None:
        QMessageBox.about(
            self, "关于",
            f"<b>{APP_NAME}</b> v{APP_VERSION}<br><br>"
            "两组车机截图批量对比：文件名自动配对、"
            "透明度叠加、像素差异高亮、区域标记、批量导出，"
            "并支持 ADB 直连截图。"
        )

    # ------------------------------------------------------------ 键盘

    def keyPressEvent(self, event) -> None:
        if event.matches(QKeySequence.Paste):
            self.paste_image()
            return
        if event.key() == Qt.Key_Left:
            self._pair_panel.select_next(-1)
            return
        if event.key() == Qt.Key_Right:
            self._pair_panel.select_next(1)
            return
        if event.key() == Qt.Key_F:
            self._workspace.fit_all()
            return
        if event.key() == Qt.Key_1:
            self._workspace.reset_zoom()
            return
        super().keyPressEvent(event)

# ------------------------------------------------------------ 关闭

def closeEvent(self, event) -> None:
        self._debounce.stop()   # 防止取消保存后 debounce 又把重算排进来
        # 先问是否保存：用户可能点「取消」，此时不应提前杀掉后台任务、
        # 也不该让界面停在「正在对比」的假状态。
        self._sync_project_from_ui()
        if self._project_path and self._project_dirty:
            answer = QMessageBox.question(
                self, "保存项目",
                f"项目有未保存的修改（忽略区域、容差等）：\n{self._project_path}\n\n是否保存？",
                QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
                QMessageBox.Save)
            if answer == QMessageBox.Cancel:
                event.ignore()
                return
            if answer == QMessageBox.Save:
                try:
                    self._project.save(self._project_path)
                except (OSError, ValueError) as exc:
                    QMessageBox.warning(self, "保存失败", str(exc))
                    event.ignore()
                    return

        # 与 _persist_dir_setting 一致：只记录仍然存在的目录
        if self._project.a_dir:
            self._persist_dir_setting("a", self._project.a_dir)
        if self._project.b_dir:
            self._persist_dir_setting("b", self._project.b_dir)

        # 断开后台回调：emit 到已销毁的 QObject 在 C++ 层会直接崩溃，
        # 靠 wait 等待并不可靠（单张大图可能远超超时）。
        try:
            self._runner.cancel()
            self._runner.one_done.disconnect(self._on_compare_one)
            self._runner.all_done.disconnect(self._on_compare_all)
            self._runner.progress.disconnect(self._on_compare_progress)
        except Exception:
            pass
        if self._prefetch_signals is not None:
            try:
                self._prefetch_signals.done.disconnect(self._on_prefetch_done)
            except Exception:
                pass
        if self._scan_signals is not None:
            try:
                self._scan_signals.done.disconnect()
            except Exception:
                pass

        # 导出线程 emit 到本窗口的槽，必须等它收尾；超时后放弃等待
        # （_on_export_* 自带的 RuntimeError 防护会兜住残余回调）。
        if self._export_pool is not None:
            self._export_pool.clear()
            self._export_pool.waitForDone(3000)
        for pool in (self._image_pool, self._scan_pool):
            if pool is not None:
                pool.clear()
                pool.waitForDone(1000)
        super().closeEvent(event)