"""可缩放/平移的图像视图：支持多图层（叠加/闪烁）、A/B 联动、忽略区域框选与拖放导入。"""
from __future__ import annotations

import os
from typing import Iterable, List, Optional

from PIL import Image
from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QTransform
from PySide6.QtWidgets import (
    QGraphicsItem,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
)

from ..constants import IMAGE_EXTS, Rect
from .image_utils import normalized_to_scene, pil_to_qpixmap, scene_to_normalized
from .style import IGNORE_BORDER_RGBA, IGNORE_FILL_RGBA


class ImageView(QGraphicsView):
    """图像查看器。

    - 滚轮：以鼠标为中心缩放
    - 中键拖动 / Alt+左键拖动：平移
    - 左键拖动：框选忽略区域（需 set_selection_allowed(True)，此时中键平移）
    - 右键点击已有忽略区：请求取消该区域
    - 双击：适应窗口
    - 支持两层图像：set_layers(base, top, opacity)
    """

    rect_selected = Signal(object)  # 归一化矩形 Rect
    cancel_requested = Signal(object)  # 归一化矩形 Rect（右键点中已有忽略区）
    view_changed = Signal()
    files_dropped = Signal(str, list)  # 组别("a"/"b")、本地路径列表
    hovered = Signal(str)  # 鼠标进入本视图，携带组别（"a"/"b"/"?"）
    unhovered = Signal(str)  # 鼠标离开本视图，携带组别

    MIN_SCALE = 0.02
    MAX_SCALE = 32.0
    MAX_FIT_FACTOR = 40.0

    def _full_viewport(self):
        """视口尺寸 + 当前被滚动条占用的空间，得到"无滚动条"时的完整区域。

        滚动条在适应计算时可能出现（比例恰好等于或略大于视口），
        若按当前视口计算会得到偏小的比例，且滚动条消失后不会重算。
        """
        w = self.viewport().width()
        h = self.viewport().height()
        hs, vs = self.horizontalScrollBar(), self.verticalScrollBar()
        if hs is not None and hs.isVisible():
            h += hs.height()
        if vs is not None and vs.isVisible():
            w += vs.width()
        return w, h

    def min_fit_scale(self) -> float:
        """当前图在视口中的适应比例，作为缩小的下界（不允许比"适应"更小）。"""
        if self._base_item is None:
            return self.MIN_SCALE
        rect = self._scene.sceneRect()
        if rect.isEmpty() or rect.width() <= 0 or rect.height() <= 0:
            return self.MIN_SCALE
        vp_w, vp_h = self._full_viewport()
        if vp_w <= 0 or vp_h <= 0:
            return self.MIN_SCALE
        fit = min(vp_w / rect.width(), vp_h / rect.height())
        # 略微放宽，避免整数取整导致无法精确回到"适应"状态
        return max(self.MIN_SCALE, fit * 0.999)

    def max_scale(self) -> float:
        """放大上界：适应比例的固定倍数，保证不同尺寸图片的放大手感一致。"""
        upper = self.MAX_SCALE
        if self._base_item is not None:
            fit = self.min_fit_scale()
            if fit > 0:
                # 至少保证能放大到 1:1
                upper = min(upper, max(1.0, fit * self.MAX_FIT_FACTOR))
        return upper

    def __init__(self, parent=None, placeholder: str = "", tag: str = "") -> None:
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self._base_item: Optional[QGraphicsPixmapItem] = None
        self._top_item: Optional[QGraphicsPixmapItem] = None
        self._ignore_items: List[QGraphicsItem] = []
        self._ignore_rects: List[Rect] = []
        self._placeholder = placeholder
        self._tag = tag
        self._selection_allowed = False
        self._zoom_locked = False
        self._defer_fit = False
        self._auto_fit = True
        self._rubber_item: Optional[QGraphicsRectItem] = None
        self._rubber_origin: Optional[QPointF] = None
        # 右键取消：记录按下位置，用于区分单击与拖动
        self._cancel_origin: Optional[QPoint] = None
        self._cancel_moved = False
        self._pan_active = False
        self._pan_start = QPointF()
        self._pan_residual = QPointF()
        self._syncing = False
        self._drop_group = ""
        self._drop_active = False

        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        self.setDragMode(QGraphicsView.NoDrag)
        self.setTransformationAnchor(QGraphicsView.NoAnchor)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        self.setViewportUpdateMode(QGraphicsView.SmartViewportUpdate)
        self.setBackgroundBrush(QColor("#101419"))
        self.setFrameShape(QGraphicsView.NoFrame)
        # 图像小于视口时居中显示
        self.setAlignment(Qt.AlignCenter)
        self.setAcceptDrops(False)

    # ------------------------------------------------------------ 拖放

    def set_drop_group(self, group: str) -> None:
        """允许把图片/文件夹拖入本视图，归属指定组（"a" / "b"）。"""
        self._drop_group = group
        self.setAcceptDrops(bool(group))
        self.viewport().setAcceptDrops(bool(group))

    def enterEvent(self, event) -> None:
        """鼠标进入视图时上报组别，供粘贴/拖放判断目标区域。"""
        if self._drop_group:
            self.hovered.emit(self._drop_group)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        """移出视图时清空 hover 归属，避免旧值残留导致粘贴进错组。"""
        if self._drop_group:
            self.unhovered.emit(self._drop_group)
        super().leaveEvent(event)

    @staticmethod
    def _local_paths(mime) -> List[str]:
        if not mime.hasUrls():
            return []
        paths = []
        for url in mime.urls():
            if url.isLocalFile():
                p = url.toLocalFile()
                if os.path.isdir(p) or os.path.splitext(p)[1].lower() in IMAGE_EXTS:
                    paths.append(p)
        return paths

    def dragEnterEvent(self, event) -> None:
        if self._drop_group and self._local_paths(event.mimeData()):
            event.acceptProposedAction()
            self._drop_active = True
            self.viewport().update()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if self._drop_active:
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dragLeaveEvent(self, event) -> None:
        if self._drop_active:
            self._drop_active = False
            self.viewport().update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        if self._drop_active:
            self._drop_active = False
            self.viewport().update()
            event.acceptProposedAction()
            self.files_dropped.emit(self._drop_group, self._local_paths(event.mimeData()))
            return
        super().dropEvent(event)

    # ------------------------------------------------------------ 内容

    def set_image(self, img: Optional[Image.Image], fit: bool = False) -> None:
        self.set_layers(img, None, fit=fit)

    def _reset_rubber(self) -> None:
        """清空框选状态；场景被清空后旧引用指向已销毁的 C++ 对象。"""
        self._rubber_item = None
        self._rubber_origin = None

    def set_layers(
        self,
        base: Optional[Image.Image],
        top: Optional[Image.Image] = None,
        opacity: float = 1.0,
        fit: bool = False,
    ) -> None:
        self._syncing = True  # 加载期间禁止对外发联动信号
        try:
            self._scene.clear()
            self._reset_rubber()
            self._base_item = None
            self._top_item = None
            self._ignore_items.clear()
            if base is not None:
                pix = pil_to_qpixmap(base)
                self._base_item = QGraphicsPixmapItem(pix)
                self._base_item.setTransformationMode(Qt.SmoothTransformation)
                self._scene.addItem(self._base_item)
                if top is not None:
                    tpix = pil_to_qpixmap(top)
                    self._top_item = QGraphicsPixmapItem(tpix)
                    self._top_item.setTransformationMode(Qt.SmoothTransformation)
                    self._top_item.setOpacity(opacity)
                    self._top_item.setZValue(1)
                    self._scene.addItem(self._top_item)
                self._scene.setSceneRect(QRectF(pix.rect()))
                self.draw_ignore_rects()
                if fit or self._auto_fit or self._zoom_locked:
                    self.fit_to_window()
            else:
                self._scene.setSceneRect(QRectF(0, 0, 640, 480))
                self.viewport().update()
        finally:
            self._syncing = False

    def set_top_opacity(self, opacity: float) -> None:
        if self._top_item is not None:
            self._top_item.setOpacity(max(0.0, min(1.0, opacity)))

    def set_top_visible(self, visible: bool) -> None:
        if self._top_item is not None:
            self._top_item.setVisible(visible)

    def has_top_layer(self) -> bool:
        return self._top_item is not None

    def has_image(self) -> bool:
        return self._base_item is not None

    def clear(self) -> None:
        self._scene.clear()
        self._reset_rubber()
        self._base_item = None
        self._top_item = None
        self._ignore_items.clear()
        self.viewport().update()

    def image_size(self) -> tuple:
        if self._base_item is None:
            return (0, 0)
        try:
            r = self._base_item.pixmap().rect()
        except RuntimeError:  # C++ 侧已销毁，Python 包装仍被持有
            self._base_item = None
            return (0, 0)
        return (r.width(), r.height())

    # ------------------------------------------------------------ 缩放

    def current_scale(self) -> float:
        return self.transform().m11()

    def zoom_to(self, scale: float, anchor_view_pos=None, allow_shrink_below_fit: bool = False) -> None:
        """缩放到指定比例。

        默认缩放下界为"适应窗口"比例、上界为适应比例 × MAX_FIT_FACTOR，
        使不同尺寸图片的缩放手感一致；100%（1:1）等显式调用可传
        allow_shrink_below_fit=True 突破下界。
        """
        cur = self.current_scale()
        # 下界取「适应窗口」比例；显式调用（1:1 等）可进一步突破。
        # 注意不能把 cur 并入下界：否则从 1:1 切入后滚轮缩小会被钳在
        # 当前值，永远无法再缩小。
        lower = self.MIN_SCALE if allow_shrink_below_fit else self.min_fit_scale()
        scale = max(lower, min(self.max_scale(), scale))
        factor = scale / max(1e-9, cur)
        if abs(factor - 1.0) < 1e-6:
            return
        # 显式缩放即退出自适应，避免下次重新渲染把用户缩放抹掉
        if not self._zoom_locked:
            self._auto_fit = False
        if anchor_view_pos is None:
            anchor_view_pos = self.viewport().rect().center()
        old_pos = self.mapToScene(anchor_view_pos)
        self.scale(factor, factor)
        new_pos = self.mapToScene(anchor_view_pos)
        delta = new_pos - old_pos
        self.translate(delta.x(), delta.y())
        self._emit_changed()

    def fit_to_window(self) -> None:
        if self._base_item is None:
            return
        rect = self._scene.sceneRect()
        if rect.isEmpty():
            return
        vp_w, vp_h = self._full_viewport()
        if vp_w <= 0 or vp_h <= 0:
            return
        scale = min(vp_w / rect.width(), vp_h / rect.height())
        scale = max(self.MIN_SCALE, min(self.MAX_SCALE, scale))
        self.resetTransform()
        self.scale(scale, scale)
        self.centerOn(rect.center())
        self._emit_changed()

    def center_content(self) -> None:
        """把图像居中显示（并排统一比例后可能残留留白）。"""
        if self._base_item is None:
            return
        rect = self._scene.sceneRect()
        if rect.isEmpty():
            return
        self.centerOn(rect.center())

    def reset_zoom(self) -> None:
        """恢复到 1:1 原始尺寸。小图的 100% 可能小于"适应"比例，需放开下界。"""
        if self._zoom_locked:
            return
        self._auto_fit = False
        self.zoom_to(1.0, allow_shrink_below_fit=True)

    def set_auto_fit(self, enabled: bool) -> None:
        self._auto_fit = enabled

    def set_zoom_locked(self, locked: bool) -> None:
        """锁定缩放：仅允许"适应窗口"，滚轮与 1:1 均失效。并排模式使用。"""
        self._zoom_locked = locked
        if locked:
            self._auto_fit = True
            self.fit_to_window()

    def set_defer_fit(self, defer: bool) -> None:
        """为 True 时尺寸变化不自行适应，交由工作区统一计算（并排等高）。"""
        self._defer_fit = defer

    # ------------------------------------------------------------ 联动

    def _scroll_ratio(self):
        hs, vs = self.horizontalScrollBar(), self.verticalScrollBar()
        h = hs.value() / hs.maximum() if hs.maximum() > 0 else 0.0
        v = vs.value() / vs.maximum() if vs.maximum() > 0 else 0.0
        return self.transform(), h, v

    def sync_from(self, other: "ImageView") -> None:
        if self._syncing or self._base_item is None or other._base_item is None:
            return
        transform, h, v = other._scroll_ratio()
        self._syncing = True
        try:
            # 只同步缩放分量：把源视图 transform 里的平移量(m31/m32)一并
            # setTransform 会与本视图的滚动位置叠加，A/B 尺寸不同时联动
            # 会逐步漂移。滚动条按归一化比例同步即已表达平移。
            s = transform.m11()
            self.setTransform(QTransform(s, 0.0, 0.0, s, 0.0, 0.0))
            hs, vs = self.horizontalScrollBar(), self.verticalScrollBar()
            hs.setValue(int(h * hs.maximum()))
            vs.setValue(int(v * vs.maximum()))
        finally:
            self._syncing = False

    def _emit_changed(self) -> None:
        if not self._syncing:
            self.view_changed.emit()

    # ------------------------------------------------------------ 忽略区域

    def set_selection_allowed(self, allowed: bool) -> None:
        self._selection_allowed = allowed
        self.setCursor(Qt.CrossCursor if allowed else Qt.ArrowCursor)

    def set_ignore_rects(self, rects: Iterable[Rect]) -> None:
        self._ignore_rects = list(rects)
        self.draw_ignore_rects()

    def _ignore_rect_at(self, view_pos: QPoint) -> Optional[Rect]:
        """返回鼠标位置命中的忽略区域（归一化矩形），未命中返回 None。"""
        if self._base_item is None or not self._ignore_rects:
            return None
        width, height = self.image_size()
        if not (width and height):
            return None
        scene_pos = self.mapToScene(view_pos)
        for rect in self._ignore_rects:
            if normalized_to_scene(rect, width, height).contains(scene_pos):
                return rect
        return None

    def draw_ignore_rects(self) -> None:
        for item in self._ignore_items:
            self._scene.removeItem(item)
        self._ignore_items.clear()
        if self._base_item is None or not self._ignore_rects:
            return
        width, height = self.image_size()
        for idx, rect in enumerate(self._ignore_rects, start=1):
            r = normalized_to_scene(rect, width, height)
            fill = QGraphicsRectItem(r)
            fill.setPen(QPen(QColor(*IGNORE_BORDER_RGBA), 0, Qt.DashLine))
            fill.setBrush(QColor(*IGNORE_FILL_RGBA))
            fill.setZValue(10)
            self._scene.addItem(fill)
            self._ignore_items.append(fill)
            label = self._scene.addText(f"忽略{idx}")
            label.setDefaultTextColor(QColor(*IGNORE_BORDER_RGBA))
            label.setPos(r.topLeft() + QPointF(4, 2))
            label.setZValue(11)
            label.setFlag(QGraphicsItem.ItemIgnoresTransformations, True)
            self._ignore_items.append(label)

    # ------------------------------------------------------------ 事件

    def wheelEvent(self, event) -> None:
        if not self.has_image():
            return
        if self._zoom_locked:
            event.accept()
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        self._auto_fit = False
        factor = 1.25 if delta > 0 else 0.8
        self.zoom_to(self.current_scale() * factor, event.position().toPoint())
        event.accept()

    def mousePressEvent(self, event) -> None:
        if not self.has_image():
            return
        # 框选优先于平移：开启框选后左键画框、右键用于取消，否则左键会先被
        # 平移分支抢走（按下即变手掌），用户根本看不到框选框。
        # 平移在框选期间仍可用中键。
        if self._selection_allowed and event.button() == Qt.LeftButton:
            self._rubber_origin = self.mapToScene(event.position().toPoint())
            self._rubber_item = QGraphicsRectItem(QRectF(self._rubber_origin, self._rubber_origin))
            self._rubber_item.setPen(QPen(QColor(*IGNORE_BORDER_RGBA), 0, Qt.DashLine))
            self._rubber_item.setBrush(QColor(*IGNORE_FILL_RGBA))
            self._rubber_item.setZValue(20)
            self._scene.addItem(self._rubber_item)
            event.accept()
            return
        if self._selection_allowed and event.button() == Qt.RightButton:
            # 右键单击 = 取消：命中原有忽略区域时提示确认，未命中不处理。
            self._cancel_origin = event.position().toPoint()
            self._cancel_moved = False
            event.accept()
            return
        if event.button() == Qt.MiddleButton or event.button() == Qt.LeftButton:
            self._pan_active = True
            self._pan_start = event.position()
            self._pan_residual = QPointF()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._pan_active:
            delta = event.position() - self._pan_start
            self._pan_start = event.position()
            # 累积浮点余量后再取整：逐次 int() 截断会丢掉不足 1px 的移动，
            # 慢速拖动时表现为「卡住不动」，且往返无法回到原位。
            self._pan_residual += delta
            dx = int(self._pan_residual.x())
            dy = int(self._pan_residual.y())
            if dx or dy:
                self._pan_residual -= QPointF(dx, dy)
                self.horizontalScrollBar().setValue(
                    self.horizontalScrollBar().value() - dx)
                self.verticalScrollBar().setValue(
                    self.verticalScrollBar().value() - dy)
            self._emit_changed()
            event.accept()
            return
        if self._rubber_item is not None and self._rubber_origin is not None:
            try:
                current = self.mapToScene(event.position().toPoint())
                self._rubber_item.setRect(QRectF(self._rubber_origin, current).normalized())
            except RuntimeError:  # 场景已被清空，旧引用失效
                self._reset_rubber()
            event.accept()
            return
        if (self._cancel_origin is not None
                and (event.position().toPoint() - self._cancel_origin).manhattanLength() > 3):
            # 右键按下后移动超过阈值即视为拖动，取消「单击清除」判定
            self._cancel_moved = True
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._pan_active and event.button() == Qt.MiddleButton:
            self._pan_active = False
            self._pan_residual = QPointF()
            self.setCursor(Qt.CrossCursor if self._selection_allowed else Qt.ArrowCursor)
            event.accept()
            return
        if self._rubber_item is not None and event.button() == Qt.LeftButton:
            try:
                rect = self._rubber_item.rect()
                self._scene.removeItem(self._rubber_item)
            except RuntimeError:  # 场景已被清空
                rect = QRectF()
            self._reset_rubber()
            width, height = self.image_size()
            if rect.width() >= 4 and rect.height() >= 4 and width and height:
                norm = scene_to_normalized(rect.intersected(self._scene.sceneRect()), width, height)
                if norm[2] > 0 and norm[3] > 0:
                    self.rect_selected.emit(norm)
            event.accept()
            return
        if (event.button() == Qt.RightButton
                and self._cancel_origin is not None):
            was_click = not self._cancel_moved
            self._cancel_origin = None
            self._cancel_moved = False
            if was_click:
                hit = self._ignore_rect_at(event.position().toPoint())
                if hit is not None:
                    self.cancel_requested.emit(hit)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._auto_fit = True
            self.fit_to_window()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def scrollContentsBy(self, dx: int, dy: int) -> None:
        super().scrollContentsBy(dx, dy)
        self._emit_changed()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._base_item is not None and (self._auto_fit or self._zoom_locked):
            # 并排模式下由工作区统一计算两侧等高比例，不能各自适应
            if self._defer_fit:
                self._emit_changed()
            else:
                self.fit_to_window()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._base_item is None:
            painter = QPainter(self.viewport())
            painter.setPen(QColor("#636e7b"))
            font = QFont("Microsoft YaHei UI")
            font.setPixelSize(14)
            painter.setFont(font)
            painter.drawText(self.viewport().rect(), Qt.AlignCenter,
                             self._placeholder or "未加载图像")
            if self._drop_active:
                self._paint_drop_hint(painter)
            return
        if self._tag:
            self._paint_tag()
        if self._drop_active:
            painter = QPainter(self.viewport())
            self._paint_drop_hint(painter)

    def _paint_drop_hint(self, painter: QPainter) -> None:
        """拖入文件时高亮整个视口并提示目标组。"""
        rect = self.viewport().rect()
        painter.setPen(QPen(QColor("#2f81f7"), 3, Qt.DashLine))
        painter.setBrush(QColor(47, 129, 247, 40))
        painter.drawRect(rect.adjusted(2, 2, -3, -3))
        label = {"a": "放入 A 组", "b": "放入 B 组"}.get(self._drop_group, "放入图片")
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(16)
        font.setBold(True)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        tw = metrics.horizontalAdvance(label) + 28
        th = metrics.height() + 14
        box = QRectF((rect.width() - tw) / 2, (rect.height() - th) / 2, tw, th)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(47, 129, 247, 220))
        painter.drawRoundedRect(box, 6, 6)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(box, Qt.AlignCenter, label)

    def _paint_tag(self) -> None:
        """左上角显示视图标签（A / B）。"""
        painter = QPainter(self.viewport())
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(12)
        font.setBold(True)
        painter.setFont(font)
        text = self._tag
        if not text:
            return
        metrics = painter.fontMetrics()
        tw = metrics.horizontalAdvance(text) + 14
        th = metrics.height() + 6
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 140))
        painter.drawRoundedRect(6, 6, tw, th, 4, 4)
        painter.setPen(QColor("#e6edf3"))
        painter.drawText(6, 6, tw, th, Qt.AlignCenter, text)