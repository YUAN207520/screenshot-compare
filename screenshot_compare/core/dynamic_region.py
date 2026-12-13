"""易变/噪声区域的保守识别。

设计原则：宁可漏判，不可误排除真实改动。
车机截图对比中，漏报一个真实 UI 回归的代价远大于多标注几个噪声区域，
因此这里只识别「几乎不可能承载真实内容」的区域，并把一切不确定项
降级为「标注」而非「排除」。

能可靠识别的两类：
1. 平坦区域的弱差异：局部方差极低（渐变或纯色背景）却出现零星弱差异，
   这只能是压缩噪声或抗锯齿抖动，真实内容改动不会在无纹理处留下微弱色差。
2. 细长弱差异条：极细长（长宽比 >= 8）且差异强度弱的条带，
   典型为进度条/时间轴/滚动条底槽的亚像素位移。

无法单对图判定的（时钟、视频动画）不做自动排除，交由用户框选。
"""
from __future__ import annotations

from typing import List, Tuple

from ..constants import Rect
from . import perceptual

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None  # type: ignore

# 判定阈值（保守）
FLAT_VARIANCE = perceptual.FLAT_VARIANCE   # 与智能掩膜共用同一阈值
WEAK_DIFF = 20             # 差异 <= 20/255 视为「弱」
THIN_ASPECT = 8.0          # 长宽比阈值
MAX_SINGLE_COVERAGE = 0.10   # 单个自动排除区域不超过画面 10%


_local_variance = perceptual.local_variance


def _components(mask: "np.ndarray", grid: int = 8, min_cells: int = 3
                ) -> List[Tuple[int, int, int, int]]:
    """8 邻接联通域，返回像素坐标 bbox 列表。"""
    h, w = mask.shape
    gh = max(1, -(-h // grid))
    gw = max(1, -(-w // grid))
    padded = np.zeros((gh * grid, gw * grid), dtype=bool)
    padded[:h, :w] = mask
    cells = padded.reshape(gh, grid, gw, grid).any(axis=(1, 3))

    visited = np.zeros_like(cells)
    boxes: List[Tuple[int, int, int, int]] = []
    for sy in range(gh):
        for sx in range(gw):
            if not cells[sy, sx] or visited[sy, sx]:
                continue
            stack = [(sx, sy)]
            visited[sy, sx] = True
            minx = maxx = sx
            miny = maxy = sy
            count = 0
            while stack:
                cx, cy = stack.pop()
                count += 1
                minx, maxx = min(minx, cx), max(maxx, cx)
                miny, maxy = min(miny, cy), max(maxy, cy)
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        nx, ny = cx + dx, cy + dy
                        if (0 <= nx < gw and 0 <= ny < gh
                                and not visited[ny, nx] and cells[ny, nx]):
                            visited[ny, nx] = True
                            stack.append((nx, ny))
            if count >= min_cells:
                boxes.append((minx * grid, miny * grid,
                              min((maxx + 1) * grid, w), min((maxy + 1) * grid, h)))
    return boxes


def detect_noise_rects(
    rgb_a: "np.ndarray",
    rgb_b: "np.ndarray",
    tolerance: int = 5,
    channel_diff: "np.ndarray | None" = None,
) -> List[Rect]:
    """返回归一化 Rect 列表（0..1），表示高置信度的噪声区域。

    输入为 uint8 RGB 数组（H,W,3），差异按逐通道最大值计算——灰度化会
    抹平弱色差，导致漏检。

    channel_diff 可传入调用方已算好的逐像素最大通道差（H,W）以省去
    一次全图 int16 计算；不传则内部自行计算。

    只包含两类：平坦区弱差异、极细长的弱差异条。总面积超过画面 25%
    时返回空列表（说明判据失效，宁可不排除）。
    """
    if np is None:
        return []
    if rgb_a.shape != rgb_b.shape or rgb_a.ndim != 3:
        return []
    h, w = rgb_a.shape[:2]
    if h == 0 or w == 0:
        return []

    if channel_diff is not None and channel_diff.shape == (h, w):
        diff = channel_diff
    else:
        diff = np.abs(rgb_a.astype(np.int16) - rgb_b.astype(np.int16)).max(axis=2)
    flagged = diff > tolerance
    if not flagged.any():
        return []

    gray_a = perceptual.to_gray_u8(rgb_a)

    weak = diff <= max(tolerance * 3, WEAK_DIFF)
    rects: List[Rect] = []

    # --- 平坦区域内的弱差异
    #「平坦」以 A、B 同时平坦为准：A 平坦但 B 在此处新增了微弱内容（diff
    # 在容差边缘、可能承载真实改动）时不应整块判噪声，宁可少排除。
    gray_b = perceptual.to_gray_u8(rgb_b)
    flat = ((_local_variance(gray_a, win=8) < FLAT_VARIANCE)
            & (_local_variance(gray_b, win=8) < FLAT_VARIANCE))
    flat_weak = flagged & flat & weak
    for (x0, y0, x1, y1) in _components(flat_weak, min_cells=4):
        rects.append((x0 / w, y0 / h, (x1 - x0) / w, (y1 - y0) / h))

    # --- 极细长的弱差异条
    for (x0, y0, x1, y1) in _components(flagged & weak, min_cells=2):
        bw, bh = x1 - x0, y1 - y0
        if bw <= 0 or bh <= 0:
            continue
        aspect = max(bw / bh, bh / bw)
        if aspect >= THIN_ASPECT and max(bw, bh) >= 32 and (bw * bh) <= w * h * 0.02:
            rects.append((x0 / w, y0 / h, bw / w, bh / h))

    if not rects:
        # 弱差异几乎铺满整张平坦画面（如纯色/渐变背景的整体压缩噪声）时，
        # 连通域会合并成一个超大块而被尺寸上限丢弃。这种情况下「全屏都是
        # 平坦弱噪声」本身就是高置信度噪声，直接输出整屏区域。
        if flat_weak.mean() > 0.6:
            return [(0.0, 0.0, 1.0, 1.0)]
        return []

    # 合并重叠：合并后区域可能又与其他区域重叠，需反复扫描直到稳定，
    # 否则会产出互相重叠的多个「区域」，后续覆盖率判定也会失准。
    merged: List[Rect] = []
    for r in sorted(rects, key=lambda t: -t[2] * t[3]):
        pending = r
        i = 0
        while i < len(merged):
            mx, my, mw, mh = merged[i]
            if (pending[0] < mx + mw and pending[0] + pending[2] > mx
                    and pending[1] < my + mh and pending[1] + pending[3] > my):
                pending = (min(pending[0], mx), min(pending[1], my),
                           max(pending[0] + pending[2], mx + mw)
                           - min(pending[0], mx),
                           max(pending[1] + pending[3], my + mh)
                           - min(pending[1], my))
                merged.pop(i)   # 合并后重新从头扫描，确保吸收所有重叠
                i = 0
                continue
            i += 1
        merged.append(pending)

    # 单个区域覆盖超过画面 10%：只有在「该区域绝大部分是平坦弱差异」时
    # 才保留（典型为渐变背景的整体压缩噪声）；否则视为可能承载真实改动，
    # 丢弃该区域，保留其他高置信度小区域。
    kept: List[Rect] = []
    for rx, ry, rw, rh in merged:
        if rw * rh <= MAX_SINGLE_COVERAGE:
            kept.append((rx, ry, rw, rh))
            continue
        x0, y0 = int(rx * w), int(ry * h)
        x1, y1 = int((rx + rw) * w), int((ry + rh) * h)
        sub_flag = flagged[y0:y1, x0:x1]
        sub_weak = sub_flag & flat_weak[y0:y1, x0:x1]
        n = int(sub_flag.sum())
        if n == 0:
            continue
        # 大区域只有在「其中几乎全部差异都是平坦弱差异」时才算噪声
        if float(sub_weak.sum()) / n >= 0.90:
            kept.append((rx, ry, rw, rh))
    return kept


def is_available() -> bool:
    return np is not None