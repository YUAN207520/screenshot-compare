"""对比工作区：并排 / 叠加 / 差异 / 闪烁 四种查看模式。"""
from __future__ import annotations

from functools import partial
from typing import List, Optional, Sequence

from PIL import Image, ImageChops, ImageFilter
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from ..constants import Rect
from ..core.diff_engine import DiffParams, DiffResult
from .image_view import ImageView
from .style import DIFF_COLOR, MISMATCH_COLOR, PASS_COLOR, WARN_COLOR

try:  # numpy 为可选加速；缺失时退化为纯 Pillow 实现
    import numpy as np
except Exception:  # pragma: no cover
    np = None  # type: ignore

MODE_SIDE = "side"
MODE_OVERLAY = "overlay"
MODE_OUTLINE = "outline"
MODE_DIFF = "diff"
MODE_BLINK = "blink"

MODE_LABELS = [
    (MODE_SIDE, "并排"),
    (MODE_OVERLAY, "叠加"),
    (MODE_OUTLINE, "描边"),
    (MODE_DIFF, "差异"),
    (MODE_BLINK, "闪烁"),
]


class CompareWorkspace(QWidget):
    """图像显示区。负责四模式渲染与联动、框选忽略区域。"""

    rect_selected = Signal(object)  # 归一化矩形
    cancel_requested = Signal(object)  # 右键点中已有忽略区（归一化矩形）
    mode_changed = Signal(str)
    files_dropped = Signal(str, list)  # 组别("a"/"b")、本地路径列表
    hover_side_changed = Signal(str)  # 鼠标所在显示区（"a"/"b"/""）

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("ContentArea")
        self._mode = MODE_SIDE
        self._img_a: Optional[Image.Image] = None
        self._img_b: Optional[Image.Image] = None  # 已对齐（若需要）
        self._img_b_raw: Optional[Image.Image] = None  # B 原图（未经缩放对齐）
        self._result: Optional[DiffResult] = None
        self._params = DiffParams()
        self._overlay_opacity = 45
        self._hover_group = ""
        # 模式间切换时复用中间合成结果（浮雕顶层 / 描边合成图），
        # 避免每次切回都重算整张 1440p 图。换图或改透明度时失效。
        self._layers_cache: dict = {}
        self._blink_showing_b = True
        self._selection_allowed = False
        self._fitting_common = False
        self._ignore_rects: List[Rect] = []

        self._blink_timer = QTimer(self)
        self._blink_timer.setInterval(600)
        self._blink_timer.timeout.connect(self._blink_tick)

        # 叠加模式重渲染防抖（描边计算较重）
        self._overlay_render_timer = QTimer(self)
        self._overlay_render_timer.setSingleShot(True)
        self._overlay_render_timer.setInterval(120)
        self._overlay_render_timer.timeout.connect(self._refresh_render)

        self._build_ui()

    # ------------------------------------------------------------ UI

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 顶部控制条
        bar = QFrame()
        bar.setFixedHeight(38)
        bar_layout = QHBoxLayout(bar)
        bar_layout.setContentsMargins(8, 4, 8, 4)
        bar_layout.setSpacing(6)

        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        self._mode_buttons = {}
        for mode, label in MODE_LABELS:
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setFixedWidth(56)
            btn.clicked.connect(partial(self.set_mode, mode))
            self._mode_group.addButton(btn)
            self._mode_buttons[mode] = btn
            bar_layout.addWidget(btn)
        self._mode_buttons[MODE_SIDE].setChecked(True)

        bar_layout.addSpacing(12)
        self._opacity_label = QLabel("透明度")
        bar_layout.addWidget(self._opacity_label)
        self._opacity_slider = QSlider(Qt.Horizontal)
        self._opacity_slider.setRange(0, 100)
        self._opacity_slider.setValue(self._overlay_opacity)
        self._opacity_slider.setFixedWidth(120)
        self._opacity_slider.valueChanged.connect(self._on_opacity_changed)
        bar_layout.addWidget(self._opacity_slider)
        self._opacity_value = QLabel(f"{self._overlay_opacity}%")
        self._opacity_value.setFixedWidth(38)
        bar_layout.addWidget(self._opacity_value)

        bar_layout.addStretch(1)
        self._stats_label = QLabel("")
        self._stats_label.setObjectName("SectionTitle")
        bar_layout.addWidget(self._stats_label)

        bar_layout.addSpacing(10)
        self._fit_btn = QPushButton("适应")
        self._fit_btn.setFixedWidth(48)
        self._fit_btn.clicked.connect(self.fit_all)
        bar_layout.addWidget(self._fit_btn)
        self._one_btn = QPushButton("1:1")
        self._one_btn.setFixedWidth(46)
        self._one_btn.clicked.connect(self.reset_zoom)
        bar_layout.addWidget(self._one_btn)
        self._zoom_label = QLabel("100%")
        self._zoom_label.setFixedWidth(50)
        self._zoom_label.setAlignment(Qt.AlignCenter)
        bar_layout.addWidget(self._zoom_label)
        root.addWidget(bar)

        # 显示区
        # 显示区：A/B 固定等分，不可拖动
        self._view_row = QWidget()
        self._view_row.setObjectName("ContentArea")
        view_layout = QHBoxLayout(self._view_row)
        view_layout.setContentsMargins(0, 0, 0, 0)
        view_layout.setSpacing(0)
        self._view_a = ImageView(placeholder="A 组（基准 / 设计稿）", tag="A")
        self._view_b = ImageView(placeholder="B 组（实际 / 车机截图）", tag="B")
        self._view_single = ImageView(placeholder="选择一组图片开始对比")
        for view in (self._view_a, self._view_b, self._view_single):
            view.rect_selected.connect(self._on_rect_selected)
            view.cancel_requested.connect(self._on_cancel_requested)
            view.view_changed.connect(self._on_view_changed)
        self._view_a.set_drop_group("a")
        self._view_b.set_drop_group("b")
        # 单视图模式下未知归属，交给主窗口按当前配对推断
        self._view_single.set_drop_group("?")
        self._view_a.files_dropped.connect(self._on_files_dropped)
        self._view_b.files_dropped.connect(self._on_files_dropped)
        self._view_single.files_dropped.connect(self._on_files_dropped)
        for view in (self._view_a, self._view_b, self._view_single):
            view.hovered.connect(self._on_view_hovered)
            view.unhovered.connect(self._on_view_unhovered)
        view_layout.addWidget(self._view_a, 1)
        # A/B 之间的竖向分割线
        self._ab_divider = QFrame()
        self._ab_divider.setFrameShape(QFrame.VLine)
        self._ab_divider.setFixedWidth(1)
        self._ab_divider.setStyleSheet("background-color: #30363d;")
        view_layout.addWidget(self._ab_divider)
        view_layout.addWidget(self._view_b, 1)
        view_layout.addWidget(self._view_single, 1)
        root.addWidget(self._view_row, 1)

        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        line.setStyleSheet("color: #30363d;")
        root.addWidget(line)

        # 底部信息条
        info = QFrame()
        info.setFixedHeight(26)
        info_layout = QHBoxLayout(info)
        info_layout.setContentsMargins(8, 2, 8, 2)
        self._info_label = QLabel("")
        info_layout.addWidget(self._info_label, 1)
        self._warning_label = QLabel("")
        self._warning_label.setStyleSheet(f"color: {WARN_COLOR};")
        info_layout.addWidget(self._warning_label, 2)
        root.addWidget(info)

        self._update_mode_visibility()

    # ------------------------------------------------------------ 状态

    def set_params(self, params: DiffParams) -> None:
        self._params = params

    def set_selection_allowed(self, allowed: bool) -> None:
        self._selection_allowed = allowed
        for view in (self._view_a, self._view_b, self._view_single):
            view.set_selection_allowed(allowed)

    def set_ignore_rects(self, rects: Sequence[Rect]) -> None:
        self._ignore_rects = list(rects)
        for view in (self._view_a, self._view_b, self._view_single):
            view.set_ignore_rects(self._ignore_rects)

    @property
    def mode(self) -> str:
        return self._mode

    # ------------------------------------------------------------ 内容

    def clear(self) -> None:
        self._img_a = None
        self._img_b = None
        self._img_b_raw = None
        self._result = None
        self._layers_cache.clear()
        self._hover_group = ""
        self._blink_timer.stop()
        self._view_a.clear()
        self._view_b.clear()
        self._view_single.clear()
        self._stats_label.setText("")
        self._info_label.setText("")
        self._warning_label.setText("")

    def show_loading(self, name: str = "") -> None:
        """显示「正在加载」占位：清掉旧图，避免用户看到上一个配对的内容。

        大图解码已移到后台线程，加载期间的界面必须立即反馈、不能空白，
        也不能残留上一张图造成误判。
        """
        self._img_a = None
        self._img_b = None
        self._img_b_raw = None
        self._result = None
        self._layers_cache.clear()
        self._hover_group = ""
        self._blink_timer.stop()
        self._view_a.clear()
        self._view_b.clear()
        self._view_single.clear()
        self._stats_label.setText("")
        self._info_label.setText(f"正在加载 {name} …" if name else "正在加载…")

    def show_pair(
        self,
        img_a: Optional[Image.Image],
        img_b: Optional[Image.Image],
        result: Optional[DiffResult],
        error: str = "",
        reset_zoom: bool = False,
        img_b_raw: Optional[Image.Image] = None,
    ) -> None:
        """显示一对图片。img_b 应为已对齐的 B 图（result 存在时）。

        img_b_raw 为未缩放的原图 B，并排模式优先用它，避免大图被降采样后发虚。
        reset_zoom=True 时先把所有视图恢复为适应窗口，用于切换配对时
        让每组缩放状态相互独立（不沿用上一组的放大状态）。
        """
        if reset_zoom:
            for view in (self._view_a, self._view_b, self._view_single):
                view.set_auto_fit(True)
                view.fit_to_window()
        self._img_a = img_a
        self._img_b = img_b
        self._img_b_raw = img_b_raw
        self._result = result
        # 换图后所有中间合成结果失效
        self._layers_cache.clear()
        self._refresh_render()
        self._update_stats(error)

    # ------------------------------------------------------------ 模式

    def set_mode(self, mode: str) -> None:
        if mode not in self._mode_buttons:
            return
        self._mode = mode
        self._mode_buttons[mode].setChecked(True)
        if mode != MODE_BLINK:
            self._blink_timer.stop()
        self._update_mode_visibility()
        self._refresh_render()
        self.mode_changed.emit(mode)

    def _update_mode_visibility(self) -> None:
        mode = self._mode
        side = mode == MODE_SIDE
        self._view_a.setVisible(side)
        self._view_b.setVisible(side)
        self._view_single.setVisible(not side)
        self._ab_divider.setVisible(side)
        # 视图显隐变化后，旧 hover 归属不再可靠，主动清空
        self._hover_group = ""
        show_opacity = mode in (MODE_OVERLAY, MODE_OUTLINE)
        self._opacity_label.setVisible(show_opacity)
        self._opacity_slider.setVisible(show_opacity)
        self._opacity_value.setVisible(show_opacity)
        # 并排模式锁定为"适应窗口"，缩放控件无意义
        for view in (self._view_a, self._view_b, self._view_single):
            view.set_zoom_locked(side)
        # 并排下由本类统一计算 A/B 等高，禁止各视图自行适应
        self._view_a.set_defer_fit(side)
        self._view_b.set_defer_fit(side)
        self._fit_btn.setVisible(not side)
        self._one_btn.setVisible(not side)
        self._zoom_label.setVisible(not side)

    def _active_view(self) -> ImageView:
        """返回当前模式下实际显示图像的视图（用于缩放状态显示）。"""
        if self._mode != MODE_SIDE:
            return self._view_single
        # 并排模式：优先有内容的视图，避免 B-only 配对时读到空的 A 视图
        if self._view_a.has_image():
            return self._view_a
        if self._view_b.has_image():
            return self._view_b
        return self._view_a

    def _refresh_render(self) -> None:
        mode = self._mode
        a, b = self._img_a, self._img_b
        if mode == MODE_SIDE:
            # 并排主要看清晰度：B 用未缩放原图，避免对齐后降采样发虚
            b_side = self._img_b_raw if self._img_b_raw is not None else b
            self._view_a.set_image(a)
            self._view_b.set_image(b_side)
            if a is not None and b_side is not None:
                self._apply_common_fit()
        elif mode == MODE_OVERLAY:
            if a is not None and b is not None:
                top = self._layers_cache.get("emboss_top")
                if top is None:
                    top = self._emboss(self._match_layer_size(a, b))
                    self._layers_cache["emboss_top"] = top
                self._view_single.set_layers(a, top, self._overlay_opacity / 100.0)
            else:
                self._view_single.set_image(a or b)
        elif mode == MODE_OUTLINE:
            if a is not None and b is not None:
                cache_key = ("outline", round(self._overlay_opacity))
                rendered = self._layers_cache.get(cache_key)
                if rendered is None:
                    top = self._match_layer_size(a, b)
                    blended = Image.blend(a, top, self._overlay_opacity / 100.0)
                    rendered = self._overlay_with_outline(blended, top)
                    # 保留 emboss_top（叠加模式复用），只淘汰旧的描边合成图，
                    # 避免拖滑块时缓存里堆积多份全尺寸渲染结果。
                    for k in [k for k in self._layers_cache
                              if isinstance(k, tuple) and k[0] == "outline"]:
                        self._layers_cache.pop(k, None)
                    self._layers_cache[cache_key] = rendered
                self._view_single.set_image(rendered)
            else:
                self._view_single.set_image(a or b)
        elif mode == MODE_DIFF:
            self._render_diff_view()
        elif mode == MODE_BLINK:
            if a is not None and b is not None:
                # 一次性建好两层，之后仅切换顶层可见性，避免反复重建场景
                top = self._match_layer_size(a, b)
                self._blink_showing_b = True
                self._view_single.set_layers(a, top, 1.0)
                self._view_single.set_top_visible(True)
                self._blink_timer.start()
            else:
                self._view_single.set_image(a or b)
        self._update_zoom_label()

    @staticmethod
    def _match_layer_size(base: Image.Image, top: Image.Image) -> Image.Image:
        """叠加/闪烁模式下两层必须同尺寸，否则顶图会溢出或留白。

        正常情况下传入的 B 已是 aligned_b；未对齐（如对比尚未完成、
        SIZE_MISMATCH 策略）时在此按 A 的显示尺寸缩放。
        """
        if top.size == base.size:
            return top
        return top.resize(base.size, Image.LANCZOS)

    @staticmethod
    def _emboss(img: Image.Image, strength: float = 1.0) -> Image.Image:
        """给图层加轻微浮雕光照，制造「浮在底图之上」的空间感。

        EMBOSS 输出以 128 为中性值（平面）。把相对 128 的偏离量按
        strength 缩放后加回原图，即得斜向光照下的层次感。
        """
        rgb = img.convert("RGB")
        embossed = rgb.convert("L").filter(ImageFilter.EMBOSS)
        shade = embossed.point(
            lambda v: max(0, min(255, int(round(128 + (v - 128) * strength)))))
        shade_rgb = Image.merge("RGB", (shade, shade, shade))
        return ImageChops.add(rgb, shade_rgb, scale=1.0, offset=-128)

    @staticmethod
    def _overlay_with_outline(blended: Image.Image, top: Image.Image,
                              threshold: int = 10,
                              color: tuple = (64, 220, 200),
                              width: int = 1) -> Image.Image:
        """在混合图上描出 B 的界面元素轮廓（抗锯齿软描边）。

        改进点：
        - 四方向梯度（上下左右错位差分取最大），细线/细文字也能检出
        - 阈值按梯度分布自适应，暗图亮图一致
        - 用 smoothstep 把梯度映射为半透明 alpha，线条边缘柔和无锯齿
        - 描边色按图像平均亮度自动提亮/压深，保证任何底色都有对比
        """
        gray = top.convert("L").filter(ImageFilter.GaussianBlur(0.7))
        w, h = gray.size
        # 四方向错位差分，取最大值作为梯度
        grad = None
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            shifted = gray.transform(
                gray.size, Image.AFFINE, (1, 0, dx, 0, 1, dy), resample=Image.NEAREST)
            d = ImageChops.difference(gray, shifted)
            grad = d if grad is None else ImageChops.lighter(grad, d)

        # 双分位数锚定真实梯度范围：p62 起笔、p96 饱和
        hist = grad.histogram()
        total = sum(hist[1:])
        lo = max(2, threshold)
        hi = max(lo + 16, threshold * 3)
        if total > 0:
            acc = 0
            got_lo = got_hi = False
            for value in range(1, 256):
                acc += hist[value]
                if not got_lo and acc >= total * 0.62:
                    lo = max(2, value)
                    got_lo = True
                if not got_hi and acc >= total * 0.96:
                    hi = max(lo + 16, value)
                    got_hi = True
                    break
        hi = min(255, hi)

        # 梯度 → 半透明 alpha（smoothstep 软过渡，形成抗锯齿线）
        # 用 256 项查找表代替逐像素 lambda，1440p 上快一个数量级
        inv = 1.0 / max(1, hi - lo)
        lut = []
        for v in range(256):
            if v <= lo:
                lut.append(0)
            elif v >= hi:
                lut.append(255)
            else:
                t = (v - lo) * inv
                lut.append(int(255 * (t * t * (3 - 2 * t))))

        if np is not None:
            grad_arr = np.asarray(grad, dtype=np.uint8)
            alpha = Image.fromarray(np.asarray(lut, dtype=np.uint8)[grad_arr])
        else:
            alpha = grad.point({v: lut[v] for v in range(256)})

        # 按图像平均亮度连续调节描边色：暗图提亮、亮图压深，中间平滑过渡
        mean_lum = gray.resize((1, 1), Image.BOX).getpixel((0, 0))
        base_c = tuple(color)
        boost = (min(255, int(base_c[0] * 1.20) + 45),
                 min(255, int(base_c[1] * 1.10) + 28),
                 min(255, int(base_c[2] * 1.10) + 28))
        deepen = (int(base_c[0] * 0.50), int(base_c[1] * 0.68),
                  int(base_c[2] * 0.68))

        def _mix(c1, c2, t: float):
            return tuple(int(round(a + (b - a) * t)) for a, b in zip(c1, c2))

        if mean_lum <= 105:
            line_c = boost
        elif mean_lum >= 190:
            line_c = deepen
        elif mean_lum <= 148:
            t = (mean_lum - 105) / 43.0
            line_c = _mix(boost, base_c, t * t * (3 - 2 * t))
        else:
            t = (mean_lum - 148) / 42.0
            line_c = _mix(base_c, deepen, t * t * (3 - 2 * t))

        # 不膨胀，仅极轻模糊：保持笔画纤细（1px 起）
        alpha = alpha.filter(ImageFilter.GaussianBlur(0.35))

        out = blended.convert("RGB")
        return Image.composite(Image.new("RGB", out.size, line_c), out, alpha)

    def _render_diff_view(self) -> None:
        a, b, res = self._img_a, self._img_b, self._result
        if a is None or b is None:
            self._view_single.set_image(a or b)
            return
        base = b
        if res is not None and res.status == "ok" and res.mask is not None and res.diff_pixels:
            from ..core.diff_engine import render_annotated
            annotated = render_annotated(base, res, self._params)
            self._view_single.set_image(annotated)
        elif res is not None and res.status == "ok":
            # 无差异：直接显示 B
            self._view_single.set_image(base)
        else:
            # 尺寸不一致等：显示 B
            self._view_single.set_image(base)

    def _apply_common_fit(self) -> None:
        """并排模式下让 A/B 的**显示高度**一致，便于按行比对。

        两图物理像素高度/宽高比通常不同（如 A 1280x720、B 2560x1600），
        统一缩放比例并不能让显示高度一致。正确做法是先求出「统一的目标
        显示高度」，再按各自图像高度分别反推缩放比例：

            target_h = min(视口高, 各图宽度填满时对应的高度)
            scale_i  = target_h / 图i像素高

        这样两图等高、都完整可见，宽度按各自宽高比不同。
        """
        va, vb = self._view_a, self._view_b
        self._fitting_common = True
        try:
            if not (va.has_image() and vb.has_image()):
                for v in (va, vb):
                    if v.has_image():
                        v.set_auto_fit(True)
                        v.fit_to_window()
                return
            wa, ha = va.image_size()
            wb, hb = vb.image_size()
            view_h = min(va.viewport().height(), vb.viewport().height())
            if not (wa and ha and wb and hb and view_h > 0):
                for v in (va, vb):
                    if v.has_image():
                        v.set_auto_fit(True)
                        v.fit_to_window()
                return
            # 各图在自身视口内按宽度填满时对应的高度
            h_if_fill_a = va.viewport().width() * ha / wa
            h_if_fill_b = vb.viewport().width() * hb / wb
            target_h = min(view_h, h_if_fill_a, h_if_fill_b)
            # 统一计算期间屏蔽视图信号，避免 zoom_to -> _emit_changed
            # -> _on_view_changed -> _apply_common_fit 递归
            va._syncing = True
            vb._syncing = True
            try:
                va.zoom_to(target_h / ha, allow_shrink_below_fit=True)
                vb.zoom_to(target_h / hb, allow_shrink_below_fit=True)
            finally:
                va._syncing = False
                vb._syncing = False
            for v in (va, vb):
                v.center_content()
        finally:
            self._fitting_common = False

    def _blink_tick(self) -> None:
        if self._img_a is None or self._img_b is None:
            self._blink_timer.stop()
            return
        self._blink_showing_b = not self._blink_showing_b
        # 底图为 A、顶图为 B：顶图可见即显示 B，隐藏即显示 A
        self._view_single.set_top_visible(self._blink_showing_b)

    # ------------------------------------------------------------ 统计

    def _update_stats(self, error: str = "") -> None:
        res, a = self._result, self._img_a
        b = self._img_b_raw if self._img_b_raw is not None else self._img_b
        parts = []
        if a is not None:
            parts.append(f"A {a.width}×{a.height}")
        if b is not None:
            parts.append(f"B {b.width}×{b.height}")
        self._info_label.setText("    ".join(parts))

        if error:
            self._stats_label.setText("")
            self._warning_label.setText(error)
            self._warning_label.setStyleSheet(f"color: {DIFF_COLOR};")
            return
        if res is None:
            self._stats_label.setText("")
            self._warning_label.setText("")
            return
        if res.status == "mismatch":
            self._stats_label.setText("尺寸不一致")
            self._stats_label.setStyleSheet(f"color: {MISMATCH_COLOR}; font-weight: 600;")
        elif res.has_diff:
            self._stats_label.setText(
                f"差异 {res.ratio:.3f}%   {res.diff_pixels:,} px   {len(res.regions)} 区域")
            self._stats_label.setStyleSheet(f"color: {DIFF_COLOR}; font-weight: 600;")
        else:
            self._stats_label.setText("完全一致")
            self._stats_label.setStyleSheet(f"color: {PASS_COLOR}; font-weight: 600;")

        # 智能模式的额外诊断信息并入提示行
        extra = []
        if getattr(res, "algo_mode", "") == "smart":
            if res.shift_dx or res.shift_dy:
                extra.append(f"已自动配准 ({res.shift_dx:+d}, {res.shift_dy:+d}) px")
            if res.edge_pixels:
                extra.append(f"已边缘容错 {res.edge_pixels:,} px")
            if res.noise_pixels:
                extra.append(f"已排除噪声 {res.noise_pixels:,} px")
        warnings = list(res.warnings) + extra
        self._warning_label.setText("；".join(warnings))
        self._warning_label.setStyleSheet(f"color: {WARN_COLOR};")

    # ------------------------------------------------------------ 缩放

    def fit_all(self) -> None:
        for view in (self._view_a, self._view_b, self._view_single):
            view.set_auto_fit(True)
            view.fit_to_window()

    def reset_zoom(self) -> None:
        for view in (self._view_a, self._view_b, self._view_single):
            view.reset_zoom()

    def _update_zoom_label(self) -> None:
        view = self._active_view()
        self._zoom_label.setText(f"{view.current_scale() * 100:.0f}%")

    def _on_view_changed(self) -> None:
        self._update_zoom_label()
        if self._mode == MODE_SIDE:
            # 并排：视图尺寸变化后统一重算两图等高（带递归保护）
            if not self._fitting_common:
                self._apply_common_fit()
            return
        sender = self.sender()
        if sender is self._view_a and self._view_a.isVisible():
            self._view_b.sync_from(self._view_a)
        elif sender is self._view_b and self._view_b.isVisible():
            self._view_a.sync_from(self._view_b)

    def _on_opacity_changed(self, value: int) -> None:
        self._overlay_opacity = value
        self._opacity_value.setText(f"{value}%")
        if self._mode in (MODE_OVERLAY, MODE_OUTLINE):
            # 透明度变化只影响合成结果，与透明度无关的缓存（如 "emboss_top"
            # 浮雕顶层）必须保留，否则切回叠加模式要整图重算。
            for key in [k for k in self._layers_cache if k != "emboss_top"]:
                self._layers_cache.pop(key, None)
            # 浮雕/描边合成都较重，拖动滑块时防抖，避免每帧重算
            self._overlay_render_timer.start()

    def _on_rect_selected(self, rect: Rect) -> None:
        self.rect_selected.emit(rect)

    def _on_cancel_requested(self, rect: Rect) -> None:
        self.cancel_requested.emit(rect)

    def _on_files_dropped(self, group: str, paths: list) -> None:
        self.files_dropped.emit(group, paths)

    def _on_view_hovered(self, group: str) -> None:
        """视图被鼠标进入：记录所在区域，供粘贴/拖放判定目标侧。"""
        self._hover_group = group
        self.hover_side_changed.emit(group)

    def _on_view_unhovered(self, group: str) -> None:
        """视图被鼠标移出：仅当离开的正是当前记录区域才清空。

        从 A 直接滑进 B 时，Qt 会先发 B 的 enterEvent 再发 A 的 leaveEvent，
        此时 _hover_group 已是 "b"，不能被 A 的离开事件误清。
        """
        if self._hover_group == group:
            self._hover_group = ""
            self.hover_side_changed.emit("")

    def hover_side(self) -> str:
        """最近一次鼠标进入的显示区："a" / "b"；单视图或未知返回空串。"""
        return "" if self._hover_group in ("", "?") else self._hover_group