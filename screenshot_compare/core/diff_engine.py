"""像素差异计算、差异区域聚类与结果渲染。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from threading import Lock
from typing import List, Optional, Sequence, Tuple

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from ..constants import (
    DEFAULT_DELTA_E,
    DEFAULT_MAX_SHIFT,
    DEFAULT_SSIM_FLOOR,
    MODE_CLASSIC,
    MODE_SMART,
    Rect,
    SIZE_MISMATCH,
    SIZE_OVERLAP,
    SIZE_SCALE,
)
from . import dynamic_region, perceptual
from .image_loader import load_rgb as _open_rgb

try:  # numpy 为可选加速；缺失时退化为纯 Pillow 实现
    import numpy as np
except Exception:  # pragma: no cover
    np = None  # type: ignore

GRID = 16
MIN_REGION_PIXELS = 4
MAX_REGIONS = 500
# 区域 bbox 填充率低于此值时按像素级连通团拆分，避免网格聚合出的跨屏大框
REGION_SPLIT_FILL = 0.12
REGION_MAX_SPLIT = 64
# 拆分后小于此像素数的孤立碎点视为噪点丢弃（单个连通团，肉眼不可辨）
SPECK_MAX_PIXELS = 16
# 像素级连通域分析上限：超过此数量说明差异成片，通常是真实改动，跳过拆分
SPECK_SCAN_LIMIT = 60000
# 纹理掩蔽：局部纹理越强，人眼可分辨的色差阈值越高（0 为关闭）
TEXTURE_MASK_GAIN = 2.4

DIFF_RED = (229, 72, 77)
DIFF_MAGENTA = (255, 0, 200)


@dataclass(frozen=True)
class Region:
    x: int
    y: int
    w: int
    h: int
    pixels: int

    def as_rect(self) -> Tuple[int, int, int, int]:
        return self.x, self.y, self.w, self.h


@dataclass
class DiffParams:
    tolerance: int = 5
    size_strategy: str = SIZE_SCALE
    ignore_rects: Sequence[Rect] = field(default_factory=tuple)
    diff_color: Tuple[int, int, int] = DIFF_RED
    overlay_alpha: int = 140
    # ---- 智能模式参数（algo_mode == MODE_CLASSIC 时全部忽略）
    algo_mode: str = MODE_SMART
    delta_e: float = DEFAULT_DELTA_E          # CIEDE2000 可感知阈值
    ssim_floor: float = DEFAULT_SSIM_FLOOR    # 结构相似度下限
    auto_register: bool = True                # 自动补偿整体微小位移
    max_shift: int = DEFAULT_MAX_SHIFT        # 配准搜索半径（像素）
    ignore_noise: bool = True                 # 自动排除高置信度噪声区域
    edge_tolerance: bool = True               # 边缘容错（消除抗锯齿抖动误报）
    edge_radius: int = 1                      # 边缘容错搜索半径（像素）

    def signature(self) -> Tuple:
        return (
            self.tolerance,
            self.size_strategy,
            tuple((round(r[0], 6), round(r[1], 6), round(r[2], 6), round(r[3], 6)) for r in self.ignore_rects),
            self.diff_color,
            self.overlay_alpha,
            self.algo_mode,
            round(self.delta_e, 3),
            round(self.ssim_floor, 3),
            self.auto_register,
            self.max_shift,
            self.ignore_noise,
            self.edge_tolerance,
            self.edge_radius,
        )


@dataclass
class DiffResult:
    status: str = "ok"  # ok / mismatch / error
    width: int = 0
    height: int = 0
    size_a: Tuple[int, int] = (0, 0)
    size_b: Tuple[int, int] = (0, 0)
    diff_pixels: int = 0
    total_pixels: int = 0
    regions: List[Region] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    error: str = ""
    # 对齐到 A 尺寸的 B 图（渲染用，不参与序列化）。
    # 每份结果持有三张全尺寸图，缓存多时内存占用大，因此允许释放；
    # 释放后用 ensure_aligned_b() 从 B 原图按 size_strategy 重新对齐。
    aligned_b: Optional[Image.Image] = None
    # 差异掩膜（'L' 模式，255=差异）
    mask: Optional[Image.Image] = None
    # 差异强度图（'L' 模式，255=最大差异），用于按强度分级渲染
    magnitude: Optional[Image.Image] = None
    # ---- 智能模式诊断信息（经典模式下保持默认值）
    algo_mode: str = MODE_CLASSIC
    # 自动配准得到的位移（像素）：把 B 平移 (shift_dx, shift_dy) 后对齐 A
    shift_dx: int = 0
    shift_dy: int = 0
    # 自动排除的噪声区域数量（归一化 Rect 已合并进实际忽略范围）
    auto_ignored: int = 0
    # 噪声排除节省的像素数（仅统计被自动排除的部分）
    noise_pixels: int = 0
    # 边缘容错消除的像素数（抗锯齿/亚像素抖动）
    edge_pixels: int = 0
    # 重建 aligned_b 所需的来源信息（不参与序列化）
    _path_b: str = ""
    _size_strategy: str = SIZE_SCALE
    # ensure_aligned_b 可能被导出线程池并发调用，重建过程需串行
    _align_lock: object = field(default_factory=Lock, repr=False, compare=False)

    @property
    def ratio(self) -> float:
        return (self.diff_pixels / self.total_pixels * 100.0) if self.total_pixels else 0.0

    @property
    def has_diff(self) -> bool:
        return self.diff_pixels > 0

    @property
    def comparable(self) -> bool:
        return self.status == "ok"

    def release_images(self) -> None:
        """释放体积最大的对齐 B 图，只保留统计数据与掩膜。

        aligned_b 可用 ensure_aligned_b() 从 B 原图重建；mask/magnitude
        是 'L' 模式单通道图（体积为 RGB 的 1/3），导出与热力图要用，
        不释放。
        """
        self.aligned_b = None

    def ensure_aligned_b(self) -> Optional[Image.Image]:
        """返回对齐后的 B 图；已被释放时从 B 原图重建。

        重建走与 compute_diff 相同的对齐规则（缩放/裁剪 + 自动配准位移），
        保证预览、导出与首次计算结果一致。
        """
        if self.aligned_b is not None:
            return self.aligned_b
        with self._align_lock:
            if self.aligned_b is not None:  # 双检：别的线程已重建
                return self.aligned_b
            if not self._path_b or not os.path.isfile(self._path_b):
                self.warnings.append("B 图已释放且来源文件不可用，无法重建预览")
                return None
            try:
                img_b = _open_rgb(self._path_b)
            except Exception as exc:
                self.warnings.append(f"重建 B 图失败：{exc}")
                return None
            if self.status != "ok":
                self.aligned_b = img_b
                return img_b
            target = (self.width, self.height)
            if target[0] > 0 and target[1] > 0 and img_b.size != target:
                if self._size_strategy == SIZE_OVERLAP:
                    img_b = img_b.crop((0, 0, min(img_b.width, target[0]),
                                        min(img_b.height, target[1])))
                else:
                    img_b = img_b.resize(target, Image.LANCZOS)
            # 重放自动配准位移，否则重建出的 B 与首次计算的对齐结果会错位
            if self.shift_dx or self.shift_dy:
                img_b = _shift_image(img_b, self.shift_dx, self.shift_dy)
            self.aligned_b = img_b
            return img_b


def _rect_px(rect: Rect, width: int, height: int) -> Optional[Tuple[int, int, int, int]]:
    """归一化矩形 → 像素矩形 (x0,y0,x1,y1)，并裁剪到图像内。"""
    nx, ny, nw, nh = rect
    x0 = int(round(nx * width))
    y0 = int(round(ny * height))
    x1 = int(round((nx + nw) * width))
    y1 = int(round((ny + nh) * height))
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(width, x1), min(height, y1)
    if x1 - x0 < 1 or y1 - y0 < 1:
        return None
    return x0, y0, x1, y1


def apply_ignore(mask: Image.Image, rects: Sequence[Rect]) -> None:
    """在掩膜上挖掉忽略区域（原地修改）。"""
    if not rects:
        return
    draw = ImageDraw.Draw(mask)
    for rect in rects:
        box = _rect_px(rect, mask.width, mask.height)
        if box:
            draw.rectangle(box, fill=0)


def _mask_from_numpy(a: Image.Image, b: Image.Image, tolerance: int):
    arr_a = np.asarray(a, dtype=np.int16)
    arr_b = np.asarray(b, dtype=np.int16)
    channel_diff = np.abs(arr_a - arr_b).max(axis=2)
    flagged = channel_diff > tolerance
    count = int(np.count_nonzero(flagged))
    mask = Image.fromarray((flagged * 255).astype(np.uint8))
    # 强度：以容差为起点，diff 越大越强；容差 0 时按原值
    magnitude = Image.fromarray(np.clip(channel_diff, 0, 255).astype(np.uint8))
    return mask, magnitude, count


_BINARY_LUT = [255 if v else 0 for v in range(256)]
_EDGE_LUT = [210 if v else 0 for v in range(256)]
_threshold_lut_cache: dict = {}
_alpha_lut_cache: dict = {}


def _threshold_lut(tolerance: int) -> List[int]:
    """容差 → 二值化 LUT（Pillow point() 传 list 走 C 层查表，比 lambda 快得多）。"""
    lut = _threshold_lut_cache.get(tolerance)
    if lut is None:
        lut = [255 if v > tolerance else 0 for v in range(256)]
        if len(_threshold_lut_cache) > 64:  # 容差取值有限，防御性上限
            _threshold_lut_cache.clear()
        _threshold_lut_cache[tolerance] = lut
    return lut


def _alpha_lut(alpha: int) -> List[int]:
    """不透明度 → 掩膜 alpha LUT。"""
    lut = _alpha_lut_cache.get(alpha)
    if lut is None:
        lut = [alpha if v else 0 for v in range(256)]
        if len(_alpha_lut_cache) > 64:
            _alpha_lut_cache.clear()
        _alpha_lut_cache[alpha] = lut
    return lut


def _mask_from_pillow(a: Image.Image, b: Image.Image, tolerance: int):
    diff = ImageChops.difference(a, b)
    r, g, bl = diff.split()
    max_diff = ImageChops.lighter(ImageChops.lighter(r, g), bl)
    mask = max_diff.point(_threshold_lut(tolerance))
    hist = mask.histogram()
    return mask, max_diff, int(hist[255])


def _mask_smart(a: Image.Image, b: Image.Image, params: DiffParams):
    """智能掩膜：经典像素差为基底，感知色差与结构判定共同「否决」误报。

    返回 (mask, magnitude, count, noise_pixels, edge_tolerated)。

    判定逻辑（多门串联，全部为「否决式」，不会凭空新增差异）：
    1. 基底：逐通道差 > tolerance（与经典模式一致，保证不漏真实改动）；
    2. 色差门：CIEDE2000 <= delta_e 的像素判为「人眼不可辨」→ 不算差异；
    3. 结构门：局部 SSIM >= ssim_floor 的像素判为「结构未变」→ 不算差异；
       但 SSIM 对高频随机噪声天然敏感，因此结构门只在「存在结构」的位置生效
       （局部方差足够大），平坦区的弱差异交给 noise_rects 处理；
    4. 边缘门：两图同处有边缘且微小位移即可对齐 → 抗锯齿抖动，不算差异；
    5. 噪声区：平坦区弱差异/细长弱差异条 → 高置信度噪声，整块排除。
    """
    if np is None:
        mask, magnitude, count = _mask_from_pillow(a, b, params.tolerance)
        return mask, magnitude, count, 0, 0

    arr_a = np.asarray(a, dtype=np.uint8)
    arr_b = np.asarray(b, dtype=np.uint8)
    h, w = arr_a.shape[:2]

    # 基底：经典逐通道差（全分辨率，最可靠）
    channel_diff = np.abs(arr_a.astype(np.int16) - arr_b.astype(np.int16)).max(axis=2)
    base_diff = channel_diff > params.tolerance
    magnitude = Image.fromarray(np.clip(channel_diff, 0, 255).astype(np.uint8))

    if not base_diff.any():
        mask = Image.new("L", (w, h), 0)
        return mask, magnitude, 0, 0, 0

    # 分析分辨率（长边不超过 ANALYSIS_MAX_SIDE）
    step = max(1, int(np.ceil(max(h, w) / float(perceptual.ANALYSIS_MAX_SIDE))))
    small_a = arr_a[::step, ::step] if step > 1 else arr_a
    small_b = arr_b[::step, ::step] if step > 1 else arr_b

    # 只在基底差异存在的区域计算色差与 SSIM，大量相同像素直接跳过。
    # 小图上先做粗筛（用降采样中心区域），大图收益尤其明显。
    base_diff_small = _resample_bool(base_diff, small_a.shape[:2])
    candidate = base_diff_small
    del base_diff_small

    gray_a_small = _to_gray(small_a)
    gray_b_small = _to_gray(small_b)

    if candidate.any():
        # 只对候选像素做 Lab 转换与色差计算，其余视为「色差不足」
        idx = np.nonzero(candidate)
        px_a = small_a[idx].reshape(-1, 3)
        px_b = small_b[idx].reshape(-1, 3)
        lab_a = perceptual.rgb_to_lab_pixels(px_a)
        lab_b = perceptual.rgb_to_lab_pixels(px_b)
        de_vals = perceptual.ciede2000_delta_flat(lab_a, lab_b)
        del lab_a, lab_b
        # 纹理掩蔽：人眼在强纹理/边缘处对小幅色差不敏感，JPEG 振铃与
        # 缩放重采样噪声恰好集中在这里。按局部纹理自适应放宽阈值，
        # 纹理越强越宽容，平坦处仍保持 JND 严格判定。
        local_tex = np.sqrt(_local_variance(gray_a_small))
        adaptive = params.delta_e * (1.0 + TEXTURE_MASK_GAIN
                                     * np.minimum(local_tex, 32.0) / 32.0)
        color_ok_small = np.zeros(candidate.shape, dtype=bool)
        color_ok_small[idx] = de_vals > adaptive[idx]
        del de_vals, idx, px_a, px_b, adaptive, local_tex
    else:
        color_ok_small = np.zeros(candidate.shape, dtype=bool)

    # 门 2：结构变化——SSIM 明显下降才算；仅在「有结构」的位置判定
    ssim_small = perceptual.ssim_map(gray_a_small, gray_b_small, win=8)
    struct_changed_small = ssim_small < params.ssim_floor
    # 局部方差小 → 平坦/噪声区，SSIM 不可靠，结构门一律放行（交给噪声判据）
    variance_small = _local_variance(gray_a_small)
    flat_small = variance_small < perceptual.FLAT_VARIANCE
    struct_ok_small = struct_changed_small | flat_small
    del ssim_small, variance_small, flat_small, struct_changed_small

    gate_small = color_ok_small | struct_ok_small
    del color_ok_small, struct_ok_small

    if step > 1:
        up = Image.fromarray((gate_small * 255).astype(np.uint8))
        gate = np.asarray(up.resize((w, h), Image.NEAREST)) > 127
    else:
        gate = gate_small
    del gate_small

    flagged = base_diff & gate
    del base_diff, gate
    count = int(np.count_nonzero(flagged))

    # 2.5) 边缘容错：消除抗锯齿/亚像素抖动的一像素边缘误报
    # 双边缘保护确保「平坦区新出现的细线/色块」等真实改动不被吞掉。
    edge_tolerated = 0
    if params.edge_tolerance and count:
        before = count
        flagged = perceptual.edge_tolerant_mask(
            arr_a, arr_b, flagged, params.tolerance,
            radius=params.edge_radius,
        )
        count = int(np.count_nonzero(flagged))
        edge_tolerated = before - count

    # 3) 自动排除高置信度噪声区域（只削减，不新增差异）
    noise_pixels = 0
    if params.ignore_noise:
        rects = dynamic_region.detect_noise_rects(
            arr_a, arr_b, params.tolerance, channel_diff=channel_diff)
        if rects:
            for rx, ry, rw, rh in rects:
                x0 = max(0, int(round(rx * w)))
                y0 = max(0, int(round(ry * h)))
                x1 = min(w, int(round((rx + rw) * w)))
                y1 = min(h, int(round((ry + rh) * h)))
                if x1 > x0 and y1 > y0:
                    sub = flagged[y0:y1, x0:x1]
                    noise_pixels += int(np.count_nonzero(sub))
                    sub[:] = False
            count = int(np.count_nonzero(flagged))

    mask = Image.fromarray((flagged * 255).astype(np.uint8))
    return mask, magnitude, count, noise_pixels, edge_tolerated


def _resample_bool(mask: "np.ndarray", target_shape: Tuple[int, int]) -> "np.ndarray":
    """布尔掩膜重采样到目标尺寸，两个方向都保持 any-pooling 的保守语义。

    放大的 NEAREST 天然满足；缩小若用 BOX + >127 阈值，实际语义是
    「块内真值占比 >50%」，块内占比不足的真实差异会被丢掉，进而让
    色差门在该处失效、真实差异被误吞。这里用最大池化实现严格 any-pooling。
    """
    th, tw = target_shape
    h, w = mask.shape
    if (h, w) == (th, tw):
        return mask
    if th >= h and tw >= w:
        img = Image.fromarray(mask.astype(np.uint8) * 255)
        return np.asarray(img.resize((tw, th), Image.NEAREST)) > 127

    # 缩小：按块做 OR 归约，保证「块内任一为真则输出为真」
    ys = (np.arange(th, dtype=np.int64) * h) // th
    xs = (np.arange(tw, dtype=np.int64) * w) // tw
    # 块内最大值：先按行归约到 (th, w)，再按列归约到 (th, tw)
    rows = np.maximum.reduceat(mask, ys, axis=0)
    return np.maximum.reduceat(rows, xs, axis=1)


_local_variance = perceptual.local_variance


def _to_gray(rgb: "np.ndarray") -> "np.ndarray":
    """RGB uint8 → 灰度 uint8（统一走 perceptual.to_gray_u8）。"""
    return perceptual.to_gray_u8(rgb)


def build_mask(a: Image.Image, b: Image.Image, params: DiffParams):
    """生成差异掩膜、强度图与差异像素数（不含忽略区域）。"""
    if np is not None:
        mask, magnitude, count = _mask_from_numpy(a, b, params.tolerance)
    else:
        mask, magnitude, count = _mask_from_pillow(a, b, params.tolerance)
    apply_ignore(mask, params.ignore_rects)
    if params.ignore_rects:
        count = mask.histogram()[255]
    return mask, magnitude, count


# ---------------------------------------------------------------- 区域聚类


def _cells_from_mask(mask: Image.Image) -> Tuple[List[List[int]], int, int]:
    """掩膜 → 活跃网格单元矩阵（1=有差异）。

    网格按 ceil(尺寸/GRID) 划分；末尾不完整的单元单独成格，
    保证小于 GRID 的图片也能正常检出区域。
    """
    if np is not None:
        arr = np.asarray(mask, dtype=np.uint8) > 0
        h, w = arr.shape
        if h == 0 or w == 0:
            return [[0]], 1, 1
        gh = max(1, -(-h // GRID))
        gw = max(1, -(-w // GRID))
        # 补齐到整数个网格，再用 any 归约
        padded = np.zeros((gh * GRID, gw * GRID), dtype=bool)
        padded[:h, :w] = arr
        cells = padded.reshape(gh, GRID, gw, GRID).any(axis=(1, 3))
        return cells.astype(int).tolist(), gw, gh
    gw = max(1, mask.width // GRID)
    gh = max(1, mask.height // GRID)
    tiny = mask.point(_BINARY_LUT).resize((gw, gh), Image.BOX)
    px = list(tiny.getdata())
    rows = [px[y * gw:(y + 1) * gw] for y in range(gh)]
    return [[1 if v > 0 else 0 for v in row] for row in rows], gw, gh


def _refine_region(mask: Image.Image, box: Tuple[int, int, int, int], min_pixels: int) -> Optional[Region]:
    """在像素级 bbox 内通过行列投影精确收紧边界并统计像素数。"""
    x0, y0, x1, y1 = box
    crop = mask.crop(box)
    bbox = crop.getbbox()
    if bbox is None:
        return None
    bbox = (bbox[0] + x0, bbox[1] + y0, bbox[2] + x0, bbox[3] + y0)
    crop2 = mask.crop(bbox)
    pixels = sum(crop2.histogram()[128:])  # 255 计数；兼容半透明
    if pixels < min_pixels:
        return None
    return Region(bbox[0], bbox[1], bbox[2] - bbox[0], bbox[3] - bbox[1], pixels)


def find_regions(mask: Image.Image, min_pixels: int = MIN_REGION_PIXELS) -> List[Region]:
    """基于网格连通域（8 邻接）提取差异区域，返回像素级精确 bbox。"""
    cells, gw, gh = _cells_from_mask(mask)
    visited = [[False] * gw for _ in range(gh)]
    regions: List[Region] = []
    for sy in range(gh):
        for sx in range(gw):
            if cells[sy][sx] == 0 or visited[sy][sx]:
                continue
            stack = [(sx, sy)]
            visited[sy][sx] = True
            minx = maxx = sx
            miny = maxy = sy
            while stack:
                cx, cy = stack.pop()
                minx, maxx = min(minx, cx), max(maxx, cx)
                miny, maxy = min(miny, cy), max(maxy, cy)
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        nx_, ny_ = cx + dx, cy + dy
                        if 0 <= nx_ < gw and 0 <= ny_ < gh and not visited[ny_][nx_] and cells[ny_][nx_]:
                            visited[ny_][nx_] = True
                            stack.append((nx_, ny_))
            box = (
                minx * GRID,
                miny * GRID,
                min((maxx + 1) * GRID, mask.width),
                min((maxy + 1) * GRID, mask.height),
            )
            region = _refine_region(mask, box, min_pixels)
            if region is not None:
                regions.extend(_split_region(mask, region))
            if len(regions) >= MAX_REGIONS:
                return sorted(regions, key=lambda r: -r.pixels)
    return sorted(regions, key=lambda r: -r.pixels)


def _split_region(mask: Image.Image, region: Region) -> List[Region]:
    """稀疏大框 → 按像素级连通域拆成紧密小框。

    网格聚合只要两个 16px 格子对角相接就会连成一片，散点压缩噪声因此
    产出「几乎整屏的红框、框内寥寥几个红点」。这里在 bbox 内做像素级
    连通域标记：每团各自收紧成自己的 bbox，填充率仍低于 MIN_FILL 的
    孤立碎点直接丢弃——它们视觉上就是噪点，不承载内容。
    """
    area = region.w * region.h
    if not area or region.pixels >= REGION_SPLIT_FILL * area:
        return [region]
    if region.pixels > SPECK_SCAN_LIMIT:
        return [region]
    if np is None:
        return [region]

    x0, y0 = region.x, region.y
    sub = np.asarray(mask.crop((x0, y0, x0 + region.w, y0 + region.h))) > 0
    if not sub.any():
        return []
    labels, count = _label_components(sub)
    if count <= 1:
        return [region]

    # 统计每团的像素数、bbox 与填充率
    flat_labels = labels.ravel()
    flat_valid = flat_labels > 0
    ys, xs = np.divmod(np.nonzero(flat_valid)[0], sub.shape[1])
    lab = flat_labels[flat_valid]
    order = np.argsort(lab, kind="stable")
    lab = lab[order]
    ys = ys[order]
    xs = xs[order]
    bounds = np.searchsorted(lab, np.arange(1, count + 2))
    pieces: List[Region] = []
    for i in range(count):
        lo, hi = int(bounds[i]), int(bounds[i + 1])
        if hi <= lo:
            continue
        px = hi - lo
        if px < SPECK_MAX_PIXELS:
            continue  # 孤立碎点：视觉上就是噪点，不承载内容
        bx0, bx1 = int(xs[lo:hi].min()), int(xs[lo:hi].max())
        by0, by1 = int(ys[lo:hi].min()), int(ys[lo:hi].max())
        bw, bh = bx1 - bx0 + 1, by1 - by0 + 1
        pieces.append(Region(x0 + bx0, y0 + by0, bw, bh, int(px)))
    if not pieces:
        return []
    pieces.sort(key=lambda r: -r.pixels)
    if len(pieces) > REGION_MAX_SPLIT:
        pieces = pieces[:REGION_MAX_SPLIT]
    return pieces


def _label_components(sub: "np.ndarray") -> Tuple["np.ndarray", int]:
    """8 邻接连通域标记。返回 (labels[>=1], 团数)。

    用行程编码 + 并查集实现：截图差异多为稀疏碎点，行程数远小于像素数，
    比逐像素 BFS 快，也避免 Python 层大循环。
    """
    h, w = sub.shape
    labels = np.zeros((h, w), dtype=np.int32)
    parent: List[int] = [0]

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    runs: List[Tuple[int, int, int, int]] = []  # (y, x_start, x_end, label)
    prev: List[Tuple[int, int, int, int]] = []
    for y in range(h):
        row = sub[y]
        if not row.any():
            prev = []
            continue
        idx = np.nonzero(row)[0]
        breaks = np.nonzero(np.diff(idx) > 1)[0]
        starts = np.concatenate(([idx[0]], idx[breaks + 1]))
        ends = np.concatenate((idx[breaks], [idx[-1]]))
        cur: List[Tuple[int, int, int, int]] = []
        for s, e in zip(starts.tolist(), ends.tolist()):
            label = 0
            # 与上一行行程比较：8 邻接允许 ±1 重叠
            for py, ps, pe, pl in prev:
                if ps - 1 <= e and s - 1 <= pe:
                    if label == 0:
                        label = pl
                    else:
                        union(label, pl)
            if label == 0:
                parent.append(len(parent))
                label = len(parent) - 1
            cur.append((y, s, e, label))
        runs.extend(cur)
        prev = cur

    for y, s, e, label in runs:
        labels[y, s:e + 1] = find(label)
    # 压缩标签编号为 1..count
    uniq = np.unique(labels)
    uniq = uniq[uniq > 0]
    remap = np.zeros(int(labels.max()) + 1, dtype=np.int32)
    for new_id, old in enumerate(uniq.tolist(), start=1):
        remap[old] = new_id
    labels = remap[labels]
    return labels, len(uniq)


# ---------------------------------------------------------------- 主入口


def compute_diff(
    img_a: Image.Image,
    img_b: Image.Image,
    params: DiffParams,
    path_b: str = "",
) -> DiffResult:
    """计算两图差异。不修改传入图像。

    path_b 用于记录 B 的来源路径，释放 aligned_b 后可按需重建。
    """
    # 统一为 RGB，保证逐通道比较与 numpy 路径一致（支持 L/P/CMYK 等输入）
    if img_a.mode != "RGB":
        img_a = img_a.convert("RGB")
    if img_b.mode != "RGB":
        img_b = img_b.convert("RGB")

    result = DiffResult(size_a=img_a.size, size_b=img_b.size)
    result._path_b = path_b
    result._size_strategy = params.size_strategy
    noise_blur = 0.0

    if img_a.size != img_b.size:
        wa, ha = img_a.size
        wb, hb = img_b.size
        if params.size_strategy == SIZE_MISMATCH:
            result.status = "mismatch"
            result.width, result.height = wa, ha
            result.warnings.append(f"尺寸不一致：A {wa}x{ha}，B {wb}x{hb}")
            result.aligned_b = img_b
            return result
        if params.size_strategy == SIZE_OVERLAP:
            w, h = min(wa, wb), min(ha, hb)
            img_a = img_a.crop((0, 0, w, h))
            img_b = img_b.crop((0, 0, w, h))
            result.warnings.append(f"仅比较重叠区域 {w}x{h}（A {wa}x{ha} / B {wb}x{hb}）")
        else:  # SIZE_SCALE
            ratio_a = wa / max(1, ha)
            ratio_b = wb / max(1, hb)
            ratio_delta = abs(ratio_a - ratio_b) / max(ratio_a, ratio_b)
            if ratio_delta > 0.05:
                # 宽高比差异大时强行缩放会把整屏内容错位，产出几乎全红的
                # 无意义结果（如 4:3 对 16:9）。此时退回「尺寸不一致」，
                # 让用户明确知道这两张图不能按比例缩放比较。
                if ratio_delta > 0.10:
                    result.status = "mismatch"
                    result.width, result.height = wa, ha
                    result.warnings.append(
                        f"宽高比差异 {ratio_delta:.0%}，无法按比例缩放比较"
                        f"（A {wa}x{ha} / B {wb}x{hb}），请检查是否为同一批截图"
                    )
                    result.aligned_b = img_b
                    return result
                result.warnings.append(
                    f"宽高比差异较大（A {wa}x{ha} / B {wb}x{hb}），缩放对比结果可能不准"
                )
            scale = max(wb / max(1, wa), hb / max(1, ha),
                        wa / max(1, wb), ha / max(1, hb))
            img_b = img_b.resize((wa, ha), Image.LANCZOS)
            # 重采样会让所有高频边缘产生 1~2px 抗锯齿差异（整屏变红）。
            # 对两图施加相同强度的高斯模糊，可把这些亚像素差异抹平，
            # 同时不影响真实内容差异（色块/图标/文字位移仍然保留）。
            if scale >= 1.25:
                noise_blur = 0.8
                img_a = img_a.filter(ImageFilter.GaussianBlur(noise_blur))
                img_b = img_b.filter(ImageFilter.GaussianBlur(noise_blur))
                result.warnings.append(
                    f"已做 {noise_blur:.1f}px 抗重采样模糊（尺寸差异 {scale:.2f}× 导致）")
            result.warnings.append(f"B 已缩放：{wb}x{hb} → {wa}x{ha}")

    if img_a.size != img_b.size:  # overlap 策略后仍不等（防御）
        w, h = min(img_a.width, img_b.width), min(img_a.height, img_b.height)
        img_a = img_a.crop((0, 0, w, h))
        img_b = img_b.crop((0, 0, w, h))

    result.algo_mode = params.algo_mode

    # 智能模式：自动配准，补偿截图时机造成的整体 1~2px 抖动
    if params.algo_mode == MODE_SMART and params.auto_register and np is not None:
        shift = _auto_register(img_a, img_b, params.max_shift)
        if shift != (0, 0):
            dx, dy = shift
            # estimate_shift 返回「B 相对 A 的位移」，要对齐需反向平移 B
            img_b = _shift_image(img_b, -dx, -dy)
            result.shift_dx, result.shift_dy = -dx, -dy
            result.warnings.append(f"自动配准：B 平移 ({-dx:+d}, {-dy:+d}) px")

    if params.algo_mode == MODE_SMART:
        mask, magnitude, count, noise_px, edge_px = _mask_smart(img_a, img_b, params)
        result.noise_pixels = noise_px
        result.edge_pixels = edge_px
        if noise_px:
            result.auto_ignored = 1
        apply_ignore(mask, params.ignore_rects)
        if params.ignore_rects:
            count = mask.histogram()[255]
    else:
        mask, magnitude, count = build_mask(img_a, img_b, params)

    regions = find_regions(mask) if count else []

    result.width, result.height = img_a.size
    result.diff_pixels = count
    result.total_pixels = img_a.width * img_a.height
    result.regions = regions
    result.aligned_b = img_b
    result.mask = mask
    result.magnitude = magnitude
    return result


def _auto_register(img_a: Image.Image, img_b: Image.Image, max_shift: int) -> Tuple[int, int]:
    """估计 B 相对 A 的整像素偏移 (dx, dy)：对齐需把 B 平移 (-dx, -dy)。

    不能先降采样再估计：2px 位移在 1/3 缩放后不足 1px，会被 FFT 量化掉。
    改为在全分辨率下裁取中心区域（尺寸受控）做相位相关，兼顾精度与耗时。
    """
    if np is None or max_shift <= 0:
        return 0, 0
    w, h = img_a.size
    # 中心裁剪，边长不超过 1024，且不触边（避开边缘延展区）
    side = min(1024, w, h)
    cx, cy = w // 2, h // 2
    box = (cx - side // 2, cy - side // 2, cx + side // 2, cy + side // 2)
    ga = np.asarray(img_a.crop(box).convert("L"), dtype=np.uint8)
    gb = np.asarray(img_b.crop(box).convert("L"), dtype=np.uint8)
    if ga.shape != gb.shape or ga.size == 0:
        return 0, 0
    dx, dy = perceptual.estimate_shift(ga, gb, max_shift=max_shift)
    return int(dx), int(dy)


def _shift_image(img: Image.Image, dx: int, dy: int) -> Image.Image:
    """整像素平移：内容向右移动 dx、向下移动 dy。

    直接用 numpy 索引平移，边界用边缘像素复制填充，避免 AFFINE 偏移
    换算易错的问题，也避免黑边引入伪差异。
    """
    if dx == 0 and dy == 0:
        return img
    arr = np.asarray(img)
    h, w = arr.shape[:2]
    # 先按位移量做边缘延展，再裁出目标窗口
    pad_x, pad_y = abs(dx), abs(dy)
    ext = np.pad(arr, ((pad_y, pad_y), (pad_x, pad_x), (0, 0)), mode="edge")
    # 延展后原点在 (pad_y, pad_x)；内容右移 dx 对应取窗口 x 起点 pad_x - dx
    x0 = pad_x - dx
    y0 = pad_y - dy
    out = ext[y0:y0 + h, x0:x0 + w]
    return Image.fromarray(np.ascontiguousarray(out))


_FONT_CACHE: dict = {}

_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
]


def _load_font(size: int) -> ImageFont.ImageFont:
    """加载支持中文的字体；找不到时退回默认字体。"""
    cached = _FONT_CACHE.get(size)
    if cached is not None:
        return cached
    font: ImageFont.ImageFont = ImageFont.load_default()
    for path in _FONT_CANDIDATES:
        if os.path.isfile(path):
            try:
                font = ImageFont.truetype(path, size)
                break
            except OSError:
                continue
    _FONT_CACHE[size] = font
    return font


def render_annotated(
    base: Image.Image,
    result: DiffResult,
    params: DiffParams,
    draw_boxes: bool = True,
) -> Image.Image:
    """在底图上高亮差异：按强度分级上色 + 区域边框序号 + 统计水印。"""
    out = base.convert("RGBA")
    if result.mask is not None and result.diff_pixels:
        mask = result.mask
        # 按差异强度分级上色：弱差异淡、强差异浓，避免整屏一片死红
        if result.magnitude is not None and result.magnitude.size == mask.size:
            strength = result.magnitude
            lo, hi = params.tolerance, max(params.tolerance + 1, 255)
            span = max(1, hi - lo)

            # 用 256 项查找表代替 point(lambda) 的逐像素 Python 回调：
            # 结果完全一致，但在 1440p 图上快一个数量级。
            # 弱差异（刚过容差）压得更淡，避免大面积淡粉；
            # 强差异保持最高不透明度，保证真实改动看得见。
            lut = []
            for v in range(256):
                if v <= lo:
                    lut.append(0)
                else:
                    curved = ((v - lo) / span) ** 0.8
                    lut.append(int(params.overlay_alpha * (0.18 + 0.82 * min(1.0, curved))))
            if np is not None:
                arr = np.asarray(strength, dtype=np.uint8)
                alpha = Image.fromarray(np.asarray(lut, dtype=np.uint8)[arr])
            else:
                table = {v: lut[v] for v in range(256)}
                alpha = strength.point(table)
            alpha = Image.composite(alpha, Image.new("L", mask.size, 0), mask)
        else:
            alpha = mask.point(_alpha_lut(params.overlay_alpha))

        # 色块边缘柔化，避免硬边像素块显得粗糙
        alpha = alpha.filter(ImageFilter.GaussianBlur(0.8))

        color = Image.new("RGBA", out.size, params.diff_color + (255,))
        overlay = color.copy()
        overlay.putalpha(alpha)
        out = Image.alpha_composite(out, overlay)

        # 差异区域轮廓：只勾「显著差异」的边界。
        # 弱差异（渐变背景、抗锯齿、重采样抖动）仅保留淡色填充，
        # 若一并描边会糊成雾状红点，掩盖真正的改动。
        edge_source = mask
        if result.magnitude is not None and result.magnitude.size == mask.size:
            strong = max(params.tolerance * 4, 24)
            edge_source = result.magnitude.point(_threshold_lut(strong))
            edge_source = ImageChops.multiply(edge_source, mask)
        core_mask = edge_source.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.MaxFilter(3))
        eroded = core_mask.filter(ImageFilter.MinFilter(3))
        edge = ImageChops.difference(core_mask, eroded)
        edge_rgba = Image.new("RGBA", out.size, params.diff_color + (0,))
        edge_rgba.putalpha(edge.point(_EDGE_LUT))
        out = Image.alpha_composite(out, edge_rgba)

        if draw_boxes:
            # 必须在 RGBA 混合模式下绘制：默认模式会直接覆写像素 alpha，
            # 随后转 RGB 丢 alpha 时半透明描边/底衬会变成不透明实色块。
            draw = ImageDraw.Draw(out, "RGBA")
            font = _load_font(max(12, min(28, out.width // 90)))
            # 覆盖超过半个画面的框没有定位价值，反而遮住全部内容，
            # 跳过且不占序号，保证可见框编号连续。
            area_limit = out.width * out.height * 0.5
            idx = 0
            for region in result.regions[:MAX_REGIONS]:
                if region.w * region.h > area_limit:
                    continue
                idx += 1
                box = (region.x, region.y, region.x + region.w, region.y + region.h)
                # 双色描边：外侧深色衬底 + 内侧亮色，任何底色都清晰
                draw.rectangle(
                    (box[0] - 1, box[1] - 1, box[2] + 1, box[3] + 1),
                    outline=(0, 0, 0, 170), width=1)
                draw.rectangle(box, outline=params.diff_color + (255,), width=2)
                # 序号标签：带圆角底衬，避免压在内容上难以辨认
                label = str(idx)
                tx, ty = region.x + 3, max(0, region.y + 1)
                try:
                    tb = draw.textbbox((tx, ty), label, font=font)
                    pad_x = 4
                    draw.rectangle(
                        (tb[0] - pad_x, tb[1] - 1, tb[2] + pad_x, tb[3] + 1),
                        fill=(params.diff_color + (215,)))
                except Exception:  # pragma: no cover
                    pass
                draw.text((tx, ty), label, fill=(255, 255, 255, 255), font=font,
                          stroke_width=1, stroke_fill=(0, 0, 0, 200))
    out = out.convert("RGB")
    _draw_stats_banner(out, result, params)
    return out


def _draw_stats_banner(img: Image.Image, result: DiffResult, params: DiffParams) -> None:
    """左上角绘制统计信息条。"""
    draw = ImageDraw.Draw(img, "RGBA")
    font = _load_font(max(12, min(24, img.width // 110)))
    text = (
        f"差异 {result.ratio:.3f}%  |  {len(result.regions)} 区域  |  "
        f"{result.diff_pixels} px  |  容差 {params.tolerance}"
    )
    if result.status == "mismatch":
        text = "尺寸不一致，未做像素对比"
    pad = 6
    try:
        bounds = draw.textbbox((0, 0), text, font=font)
        tw, th = bounds[2] - bounds[0], bounds[3] - bounds[1]
        offset_y = pad - bounds[1]
    except Exception:  # pragma: no cover
        tw, th = len(text) * 7, 13
        offset_y = 0
    draw.rectangle((0, 0, tw + pad * 2, th + pad * 2), fill=(0, 0, 0, 150))
    draw.text((pad, offset_y + pad), text, fill=(255, 255, 255, 235), font=font)


def render_heat(mask: Image.Image, color: Tuple[int, int, int] = DIFF_RED) -> Image.Image:
    """差异高亮图：黑底 + 差异色。"""
    out = Image.new("RGB", mask.size, (0, 0, 0))
    out.paste(color, mask=mask.point(_BINARY_LUT))
    return out


def render_side_by_side(a: Image.Image, b: Image.Image, gap: int = 16) -> Image.Image:
    """左右并排图（B 与 A 同尺寸）。"""
    if a.size != b.size:
        b = b.resize(a.size, Image.LANCZOS)
    canvas = Image.new("RGB", (a.width * 2 + gap, a.height), (28, 30, 36))
    canvas.paste(a, (0, 0))
    canvas.paste(b, (a.width + gap, 0))
    return canvas


# ---------------------------------------------------------------- 缩略图


def make_thumbnail(source, max_side: int = 96) -> Image.Image:
    """生成列表缩略图；source 可为路径或 PIL 图像。"""
    if isinstance(source, str):
        if not os.path.isfile(source):
            return Image.new("RGB", (max_side, max_side), (40, 44, 52))
        with Image.open(source) as opened:
            opened.draft("RGB", (max_side, max_side))
            img = opened.convert("RGB")
    else:
        img = source.copy()
    img.thumbnail((max_side, max_side), Image.LANCZOS)
    return img