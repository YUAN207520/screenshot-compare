"""配对结果列表：状态、缩略图、差异占比与筛选排序。"""
from __future__ import annotations

import os
import threading
from collections import OrderedDict
from typing import Dict, List, Optional

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.diff_engine import DiffResult, make_thumbnail
from ..core.image_loader import ImagePair
from .image_utils import pil_to_qimage
from .style import DIFF_COLOR, MISMATCH_COLOR, PASS_COLOR, WARN_COLOR

FILTER_ALL = "all"
FILTER_DIFF = "diff"
FILTER_UNMATCHED = "unmatched"
FILTER_MISMATCH = "mismatch"

FILTER_OPTIONS = [
    (FILTER_ALL, "全部"),
    (FILTER_DIFF, "仅差异"),
    (FILTER_MISMATCH, "尺寸不一致"),
    (FILTER_UNMATCHED, "未匹配"),
]

SORT_OPTIONS = [
    ("name", "按名称"),
    ("ratio", "按差异占比"),
]

STATUS_COLORS = {
    "diff": DIFF_COLOR,
    "pass": PASS_COLOR,
    "mismatch": MISMATCH_COLOR,
    "unmatched": WARN_COLOR,
}


class _ThumbSignals(QObject):
    done = Signal(str, int, object)  # 路径、修改时间戳、QImage（失败为 None）


class _ThumbTask(QRunnable):
    """后台解码缩略图。

    列表重建时若在主线程逐个 make_thumbnail，百对以上图片会明显卡顿；
    这里把解码+缩放丢到线程池，完成后用信号回主线程生成 QIcon。
    """

    def __init__(self, path: str, mtime: int, size: int, signals: _ThumbSignals) -> None:
        super().__init__()
        self._path = path
        self._mtime = mtime
        self._size = size
        self._signals = signals
        self.setAutoDelete(True)

    def run(self) -> None:
        try:
            thumb = make_thumbnail(self._path, self._size)
            qimg = pil_to_qimage(thumb)
        except Exception:
            qimg = None
        # 对话框可能已销毁；emit 失败直接忽略
        try:
            self._signals.done.emit(self._path, self._mtime, qimg)
        except RuntimeError:
            pass


class PairListPanel(QWidget):
    """配对列表 + 筛选 + 搜索。"""

    current_changed = Signal(int)  # 当前逻辑索引（-1 为无）
    request_compare = Signal()

    ROLE_PAIR_INDEX = Qt.UserRole + 1
    ROLE_SORT_KEY = Qt.UserRole + 2
    ROLE_THUMB_KEY = Qt.UserRole + 3
    THUMB_CACHE_LIMIT = 800

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._pairs: List[ImagePair] = []
        self._results: Dict[int, DiffResult] = {}
        self._errors: Dict[int, str] = {}
        self._filter = FILTER_ALL
        self._sort = "name"
        self._search = ""
        self._thumb_size = 64
        self._current_pair_index = -1
        self._thumb_cache: "OrderedDict[tuple, QIcon]" = OrderedDict()
        # 缩略图 key -> 当前列表中持有该 key 的 item，避免后台回填时全表扫描
        self._thumb_rows: Dict[tuple, List[QListWidgetItem]] = {}
        # 配对索引 -> 行号，供结果更新时快速定位
        self._row_of_index: Dict[int, int] = {}
        # 已在后台请求中 / 解码失败 的 key，避免每次都重复排队
        self._thumb_pending: set = set()
        self._thumb_failed: set = set()
        self._thumb_lock = threading.Lock()
        self._thumb_signals = _ThumbSignals(self)
        self._thumb_signals.done.connect(self._on_thumb_ready)
        self._thumb_pool = QThreadPool(self)
        self._thumb_pool.setMaxThreadCount(max(2, min(4, os.cpu_count() or 2)))
        self._rebuild_timer = QTimer(self)
        self._rebuild_timer.setSingleShot(True)
        self._rebuild_timer.setInterval(120)
        self._rebuild_timer.timeout.connect(self.rebuild)

        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        row1 = QHBoxLayout()
        row1.setSpacing(4)
        self._filter_box = QComboBox()
        for value, label in FILTER_OPTIONS:
            self._filter_box.addItem(label, value)
        self._filter_box.currentIndexChanged.connect(self._on_filter_changed)
        row1.addWidget(self._filter_box, 1)
        self._sort_box = QComboBox()
        for value, label in SORT_OPTIONS:
            self._sort_box.addItem(label, value)
        self._sort_box.currentIndexChanged.connect(self._on_sort_changed)
        row1.addWidget(self._sort_box, 1)
        layout.addLayout(row1)

        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText("搜索文件名…")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(self._on_search_changed)
        layout.addWidget(self._search_edit)

        self._summary_label = QLabel("尚未导入图片")
        layout.addWidget(self._summary_label)

        self._list = QListWidget()
        self._list.setIconSize(QSize(self._thumb_size, self._thumb_size))
        self._list.setAlternatingRowColors(False)
        self._list.setSelectionMode(QAbstractItemView.SingleSelection)
        self._list.currentRowChanged.connect(self._on_row_changed)
        self._list.itemDoubleClicked.connect(lambda _it: self.request_compare.emit())
        layout.addWidget(self._list, 1)

    def attach_list_action(self, action) -> None:
        """把一个 QAction 挂到列表控件上，使快捷键仅在列表获得焦点时生效。

        用于 Delete 这类破坏性操作：焦点在搜索框时按 Delete 必须只编辑文本。
        """
        action.setShortcutContext(Qt.WidgetWithChildrenShortcut)
        self._list.addAction(action)

    # ------------------------------------------------------------ 数据

    def set_pairs(self, pairs: List[ImagePair]) -> None:
        self._pairs = list(pairs)
        self._results.clear()
        self._errors.clear()
        self._current_pair_index = -1
        self._thumb_cache.clear()
        self._thumb_failed.clear()
        with self._thumb_lock:
            self._thumb_pending.clear()
        self.rebuild()

    def pair_count(self) -> int:
        return len(self._pairs)

    def pair_at(self, index: int) -> Optional[ImagePair]:
        if 0 <= index < len(self._pairs):
            return self._pairs[index]
        return None

    def current_pair_index(self) -> int:
        return self._current_pair_index

    def set_result(self, index: int, result: Optional[DiffResult], error: str = "") -> None:
        if result is None and not error:
            self._results.pop(index, None)
            self._errors.pop(index, None)
        elif error:
            self._errors[index] = error
            self._results.pop(index, None)
        else:
            self._results[index] = result  # type: ignore[assignment]
            self._errors.pop(index, None)
        if self._needs_rebuild_after_result(index):
            self._schedule_rebuild()
        else:
            self._update_item(index)
        self._update_summary()

    def _schedule_rebuild(self) -> None:
        """把连续结果到来引发的重建合并成一次，避免批量对比时列表抖动。"""
        if not self._rebuild_timer.isActive():
            self._rebuild_timer.start()

    def _needs_rebuild_after_result(self, index: int) -> bool:
        """筛选或按占比排序时，新结果会改变该行可见性/次序，需要重建列表。"""
        if self._filter != FILTER_ALL or self._sort == "ratio":
            return True
        # 该项当前没有被渲染（例如被筛选隐藏），无需更新行
        return index not in self._row_of_index

    def _rebuild_row_index(self) -> None:
        """建立 配对索引 -> 行号 的映射，避免每次 O(n) 线性搜索。"""
        self._row_of_index = {}
        for row in range(self._list.count()):
            idx = self._list.item(row).data(self.ROLE_PAIR_INDEX)
            if idx is not None:
                self._row_of_index[int(idx)] = row

    def clear_results(self) -> None:
        self._results.clear()
        self._errors.clear()
        self._rebuild_timer.stop()
        self.rebuild()

    def result_of(self, index: int) -> Optional[DiffResult]:
        return self._results.get(index)

    def error_of(self, index: int) -> str:
        return self._errors.get(index, "")

    # ------------------------------------------------------------ 列表重建

    def rebuild(self) -> None:
        selected = self._current_pair_index
        self._list.blockSignals(True)
        self._list.clear()
        # 旧 item 已被销毁，缩略图回填索引必须同步作废
        self._thumb_rows.clear()
        order = list(range(len(self._pairs)))
        order = [i for i in order if self._passes_filter(self._pairs[i], i)]
        if self._sort == "ratio":
            order.sort(key=lambda i: self._sort_ratio(i), reverse=True)
        for idx in order:
            item = QListWidgetItem()
            item.setData(self.ROLE_PAIR_INDEX, idx)
            self._list.addItem(item)
            self._decorate(item, self._pairs[idx], idx)
        self._list.blockSignals(False)
        self._rebuild_row_index()

        # 恢复选中项
        restored = -1
        for row in range(self._list.count()):
            if self._list.item(row).data(self.ROLE_PAIR_INDEX) == selected:
                restored = row
                break
        if restored >= 0:
            self._list.setCurrentRow(restored)
        elif self._list.count() > 0 and selected < 0:
            self._list.setCurrentRow(0)
        else:
            # 原选中项已被过滤/删除，列表实际无选中：必须同步清空缓存索引，
            # 否则 current_pair_index() 仍返回旧值，主窗口会显示错误配对。
            self._current_pair_index = -1
            self.current_changed.emit(-1)
        self._update_summary()

    def _passes_filter(self, pair: ImagePair, index: int) -> bool:
        if self._search:
            needle = self._search.lower()
            haystack = " ".join(filter(None, [
                pair.a.name if pair.a else "",
                pair.b.name if pair.b else "",
            ])).lower()
            if needle not in haystack:
                return False
        res = self._results.get(index)
        has_error = index in self._errors
        if self._filter == FILTER_ALL:
            return True
        if self._filter == FILTER_DIFF:
            return bool(has_error or (res and (res.has_diff or res.status == "mismatch")))
        if self._filter == FILTER_MISMATCH:
            return bool(res and res.status == "mismatch")
        if self._filter == FILTER_UNMATCHED:
            return not pair.is_comparable
        return True

    def _sort_ratio(self, index: int) -> float:
        if index in self._errors:
            return 100.0
        res = self._results.get(index)
        if res is None:
            return -1.0
        if res.status == "mismatch":
            return -0.5
        return res.ratio

    def _decorate(self, item: QListWidgetItem, pair: ImagePair, index: int) -> None:
        res = self._results.get(index)
        error = self._errors.get(index)
        if error:
            color, text = DIFF_COLOR, "读取失败"
        elif res is not None and res.status == "mismatch":
            color, text = MISMATCH_COLOR, "尺寸不一致"
        elif res is not None and res.has_diff:
            color, text = DIFF_COLOR, f"{res.ratio:.3f}%"
        elif res is not None:
            color, text = PASS_COLOR, "一致"
        elif not pair.is_comparable:
            color, text = WARN_COLOR, "未匹配"
        else:
            color, text = "#768390", "待对比"

        source_path = None
        if pair.b is not None and os.path.isfile(pair.b.path):
            source_path = pair.b.path
        elif pair.a is not None:
            source_path = pair.a.path
        if source_path:
            try:
                self._thumb_icon(source_path, item)
            except Exception:
                pass

        item.setText(f"{pair.display_name}\n{text}")
        item.setForeground(QColor(color))
        item.setToolTip(
            f"A: {pair.a.path if pair.a else '(缺失)'}\nB: {pair.b.path if pair.b else '(缺失)'}"
        )
        item.setData(self.ROLE_SORT_KEY, self._sort_ratio(index))

    def _thumb_icon(self, path: str, item: QListWidgetItem) -> None:
        """取缩略图图标；缓存未命中时后台解码，就绪后再回填。

        主线程不再解码图片，列表重建因此不会被大图拖慢。
        """
        try:
            mtime = int(os.path.getmtime(path))
        except OSError:
            mtime = 0
        key = (path, mtime, self._thumb_size)
        item.setData(self.ROLE_THUMB_KEY, key)
        icon = self._thumb_cache.get(key)
        if icon is not None:
            self._thumb_cache.move_to_end(key)
            item.setIcon(icon)
            return
        self._thumb_rows.setdefault(key, [])
        if not any(it is item for it in self._thumb_rows[key]):
            self._thumb_rows[key].append(item)
        if key in self._thumb_failed:
            return
        with self._thumb_lock:
            if key in self._thumb_pending:
                return
            self._thumb_pending.add(key)
        self._thumb_pool.start(
            _ThumbTask(path, mtime, self._thumb_size, self._thumb_signals))

    def _on_thumb_ready(self, path: str, mtime: int, qimg) -> None:
        """后台缩略图就绪：写入缓存并回填当前可见行的图标。"""
        key = (path, mtime, self._thumb_size)
        with self._thumb_lock:
            self._thumb_pending.discard(key)
        if qimg is None:
            # 解码失败不永久拉黑：用户可能修复了图片或恢复了文件，
            # 只在本轮 rebuild 内跳过，下次 set_pairs 会重试。
            if len(self._thumb_failed) >= self.THUMB_CACHE_LIMIT:
                self._thumb_failed.clear()
            self._thumb_failed.add(key)
            return
        icon = QIcon(QPixmap.fromImage(qimg))
        # 超限时只淘汰最久未用的，避免整表清空导致可见行图标集体消失
        while len(self._thumb_cache) >= self.THUMB_CACHE_LIMIT:
            try:
                self._thumb_cache.popitem(last=False)
            except KeyError:
                break
        self._thumb_cache[key] = icon
        self._thumb_cache.move_to_end(key)
        # 只回填仍存活在列表中的 item（rebuild 后旧 item 已被销毁）
        alive = [it for it in self._thumb_rows.get(key, [])
                 if self._is_item_alive(it)]
        for it in alive:
            it.setIcon(icon)
        if alive:
            self._thumb_rows[key] = alive
        else:
            self._thumb_rows.pop(key, None)

    def _is_item_alive(self, item: QListWidgetItem) -> bool:
        """判断 item 是否仍挂在当前列表里（rebuild 会清空重建）。"""
        try:
            return item.listWidget() is self._list
        except RuntimeError:
            return False

    def _update_item(self, index: int) -> None:
        if index < 0 or index >= len(self._pairs):
            return
        row = self._row_of_index.get(index)
        if row is None or row >= self._list.count():
            return
        item = self._list.item(row)
        if item.data(self.ROLE_PAIR_INDEX) != index:
            return
        self._decorate(item, self._pairs[index], index)

    def _update_summary(self) -> None:
        total = len(self._pairs)
        if total == 0:
            self._summary_label.setText("尚未导入图片")
            return
        compared = len(self._results) + len(self._errors)
        diff = sum(1 for r in self._results.values() if r.has_diff or r.status == "mismatch")
        pass_ = sum(1 for r in self._results.values() if not r.has_diff and r.status == "ok")
        unmatched = sum(1 for p in self._pairs if not p.is_comparable)
        self._summary_label.setText(
            f"共 {total} · 已对比 {compared} · 差异 {diff} · 一致 {pass_} · 未匹配 {unmatched}"
        )

    # ------------------------------------------------------------ 交互

    def _on_filter_changed(self, _index: int) -> None:
        self._filter = self._filter_box.currentData()
        self.rebuild()

    def _on_sort_changed(self, _index: int) -> None:
        self._sort = self._sort_box.currentData()
        self.rebuild()

    def _on_search_changed(self, text: str) -> None:
        self._search = text.strip()
        # 逐键同步重建在千级配对下会明显卡顿，复用既有防抖定时器
        self._schedule_rebuild()

    def _on_row_changed(self, row: int) -> None:
        if row < 0:
            self._current_pair_index = -1
            return
        index = self._list.item(row).data(self.ROLE_PAIR_INDEX)
        self._current_pair_index = int(index)
        self.current_changed.emit(self._current_pair_index)

    def select_pair(self, index: int) -> None:
        row = self._row_of_index.get(index)
        if row is not None and 0 <= row < self._list.count():
            self._list.setCurrentRow(row)

    def select_next(self, step: int = 1) -> None:
        row = self._list.currentRow()
        new_row = row + step
        if 0 <= new_row < self._list.count():
            self._list.setCurrentRow(new_row)

    def set_thumb_size(self, size: int) -> None:
        self._thumb_size = size
        self._list.setIconSize(QSize(size, size))
        self.rebuild()

    def visible_indices(self) -> List[int]:
        return [int(self._list.item(row).data(self.ROLE_PAIR_INDEX))
                for row in range(self._list.count())]