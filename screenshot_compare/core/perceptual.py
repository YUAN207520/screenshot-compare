"""感知算法工具箱：CIEDE2000 色差、SSIM 结构相似度、FFT 相位相关配准。

全部基于 numpy 实现，无需额外依赖。设计目标：
- 车机截图对比场景下，区分「人眼可见的真实改动」与「抗锯齿/压缩/亚像素抖动」；
- 大图（1440p~4K）可控内存与耗时；
- 每个函数可在无 numpy 环境下优雅降级（调用方负责判断）。
"""
from __future__ import annotations

from typing import Tuple

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None  # type: ignore

# 大图分析时的工作分辨率上限（长边像素）。超过则先降采样做判据，
# 再由判据在原分辨率上复核，兼顾速度与精度。
ANALYSIS_MAX_SIDE = 1280

# 局部方差低于此值视为平坦区（std < 2），该处 SSIM 不可靠
FLAT_VARIANCE = 4.0


# ---------------------------------------------------------------- sRGB → Lab


# sRGB 8bit → 线性 [0,1] 查表，模块级只算一次（每次对比被调用很多次）
_SRGB_LUT = np.linspace(0.0, 1.0, 256)
_SRGB_LUT = np.where(_SRGB_LUT <= 0.04045, _SRGB_LUT / 12.92,
                     ((_SRGB_LUT + 0.055) / 1.055) ** 2.4)

# sRGB → XYZ 转换矩阵（D65 白点），模块级常量避免每次调用重建
_RGB_TO_XYZ = np.array([
    [0.4124564, 0.3575761, 0.1804375],
    [0.2126729, 0.7151522, 0.0721750],
    [0.0193339, 0.1191920, 0.9503041],
], dtype=np.float32)
_D65_WHITE = np.array([0.95047, 1.00000, 1.08883], dtype=np.float32)
_LAB_EPS = 216.0 / 24389.0
_LAB_KAPPA = 24389.0 / 27.0


def _srgb_to_linear(arr: "np.ndarray") -> "np.ndarray":
    """sRGB 8bit → 线性 [0,1]，向量化查表。"""
    return _SRGB_LUT[arr]


def rgb_to_lab(rgb: "np.ndarray") -> "np.ndarray":
    """uint8 RGB(H,W,3) → float32 Lab(H,W,3)。D65 白点，与 CIEDE2000 配套。"""
    lin = _srgb_to_linear(rgb).astype(np.float32)
    xyz = (lin @ _RGB_TO_XYZ.T) / _D65_WHITE
    f = np.where(xyz > _LAB_EPS, np.cbrt(xyz), (_LAB_KAPPA * xyz + 16.0) / 116.0)
    fx, fy, fz = f[..., 0], f[..., 1], f[..., 2]
    lab = np.empty_like(f)
    lab[..., 0] = 116.0 * fy - 16.0
    lab[..., 1] = 500.0 * (fx - fy)
    lab[..., 2] = 200.0 * (fy - fz)
    return lab


# ---------------------------------------------------------------- CIEDE2000

def ciede2000_delta(lab1: "np.ndarray", lab2: "np.ndarray") -> "np.ndarray":
    """逐像素 CIEDE2000 色差（kL=kC=kH=1）。

    论文实现（Sharma et al. 2005），全向量化。
    返回 float32 (H,W)，典型可感知阈值：1.0 勉强可见，2.3 JND，5 明显。
    """
    L1, a1, b1 = lab1[..., 0], lab1[..., 1], lab1[..., 2]
    L2, a2, b2 = lab2[..., 0], lab2[..., 1], lab2[..., 2]

    C1 = np.sqrt(a1 * a1 + b1 * b1)
    C2 = np.sqrt(a2 * a2 + b2 * b2)
    C_avg = (C1 + C2) * 0.5

    C7 = C_avg ** 7
    G = 0.5 * (1.0 - np.sqrt(C7 / (C7 + 25.0 ** 7)))

    a1p = (1.0 + G) * a1
    a2p = (1.0 + G) * a2
    C1p = np.sqrt(a1p * a1p + b1 * b1)
    C2p = np.sqrt(a2p * a2p + b2 * b2)

    h1p = np.degrees(np.arctan2(b1, a1p)) % 360.0
    h2p = np.degrees(np.arctan2(b2, a2p)) % 360.0
    h1p = np.where(C1p == 0.0, 0.0, h1p)
    h2p = np.where(C2p == 0.0, 0.0, h2p)

    dLp = L2 - L1
    dCp = C2p - C1p

    dhp = h2p - h1p
    dhp = np.where(dhp > 180.0, dhp - 360.0, dhp)
    dhp = np.where(dhp < -180.0, dhp + 360.0, dhp)
    dhp = np.where((C1p * C2p) == 0.0, 0.0, dhp)
    dHp = 2.0 * np.sqrt(C1p * C2p) * np.sin(np.radians(dhp * 0.5))

    Lp_avg = (L1 + L2) * 0.5
    Cp_avg = (C1p + C2p) * 0.5

    hsum = h1p + h2p
    habs = np.abs(h1p - h2p)
    hp_avg = np.where(habs <= 180.0, hsum * 0.5,
                      np.where(hsum < 360.0, (hsum + 360.0) * 0.5,
                               (hsum - 360.0) * 0.5))
    hp_avg = np.where((C1p * C2p) == 0.0, hsum, hp_avg)

    T = (1.0
         - 0.17 * np.cos(np.radians(hp_avg - 30.0))
         + 0.24 * np.cos(np.radians(2.0 * hp_avg))
         + 0.32 * np.cos(np.radians(3.0 * hp_avg + 6.0))
         - 0.20 * np.cos(np.radians(4.0 * hp_avg - 63.0)))

    dtheta = 30.0 * np.exp(-(((hp_avg - 275.0) / 25.0) ** 2))
    Cp7 = Cp_avg ** 7
    RC = 2.0 * np.sqrt(Cp7 / (Cp7 + 25.0 ** 7))
    LT = (Lp_avg - 50.0) ** 2
    SL = 1.0 + (0.015 * LT) / np.sqrt(20.0 + LT)
    SC = 1.0 + 0.045 * Cp_avg
    SH = 1.0 + 0.015 * Cp_avg * T
    RT = -np.sin(np.radians(2.0 * dtheta)) * RC

    tL = dLp / SL
    tC = dCp / SC
    tH = dHp / SH

    return np.sqrt(tL * tL + tC * tC + tH * tH + RT * tC * tH).astype(np.float32)


# ---------------------------------------------------------------- SSIM


def ssim_map(gray1: "np.ndarray", gray2: "np.ndarray", win: int = 8) -> "np.ndarray":
    """局部 SSIM 图，返回 float32 [0,1]。

    用 box 平均代替高斯窗（更快，对截图这类锐利图像足够）。
    基于积分图实现，复杂度与窗口大小无关。

    注意：纯色平坦区域（局部方差均为 0）的 SSIM 在数学上无定义
    （0/0），浮点下会退化成噪声值。这类区域不可能承载结构变化，
    因此方差低于 MIN_VARIANCE 的位置直接返回 1.0。
    """
    x = gray1.astype(np.float32)
    y = gray2.astype(np.float32)
    C1 = (0.01 * 255.0) ** 2
    C2 = (0.03 * 255.0) ** 2

    def box_mean(a: "np.ndarray") -> "np.ndarray":
        r = max(1, win // 2)
        pad = np.pad(a, r, mode="edge")
        ii = pad.cumsum(0).cumsum(1)
        ii = np.pad(ii, ((1, 0), (1, 0)))
        k = 2 * r + 1
        s = (ii[k:, k:] - ii[:-k, k:] - ii[k:, :-k] + ii[:-k, :-k])
        return s / float(k * k)

    ux = box_mean(x)
    uy = box_mean(y)
    uxx = box_mean(x * x)
    uyy = box_mean(y * y)
    uxy = box_mean(x * y)

    vx = np.maximum(uxx - ux * ux, 0.0)
    vy = np.maximum(uyy - uy * uy, 0.0)
    vxy = uxy - ux * uy

    num = (2.0 * ux * uy + C1) * (2.0 * vxy + C2)
    den = (ux * ux + uy * uy + C1) * (vx + vy + C2)
    ssim = np.clip(num / np.maximum(den, 1e-8), 0.0, 1.0)

    # 两图局部方差同时近似为零 → 平坦区，不存在结构，判为完全相似
    flat = (vx + vy) < 1e-3
    ssim = np.where(flat, 1.0, ssim)
    return ssim


# ---------------------------------------------------------------- 相位相关配准


def estimate_shift(
    gray1: "np.ndarray",
    gray2: "np.ndarray",
    max_shift: int = 4,
) -> Tuple[int, int]:
    """FFT 相位相关估计整像素位移（取整到像素，不做亚像素插值）。

    返回 (dx, dy)，语义是「gray2 相对 gray1 偏移了多少」，即把 gray2
    平移 (-dx, -dy) 后与 gray1 对齐。
    仅用于补偿截图截取时机造成的 1~2px 整体抖动。

    注意：调用方必须按上述语义反向平移 gray2，切勿按「直接平移 (dx,dy)
    即可对齐」理解——相位相关的峰值方向与直觉相反。
    """
    h, w = gray1.shape
    # 加 Hanning 窗抑制边界不连续导致的频谱泄漏
    wy = np.hanning(h).astype(np.float32)[:, None]
    wx = np.hanning(w).astype(np.float32)[None, :]
    win = wy * wx

    f1 = np.fft.rfft2(gray1.astype(np.float32) * win)
    f2 = np.fft.rfft2(gray2.astype(np.float32) * win)
    cross = f1 * np.conj(f2)
    mag = np.abs(cross)
    cross = cross / np.maximum(mag, 1e-8)
    corr = np.fft.irfft2(cross, s=(h, w))

    # 只在 ±max_shift 范围内找峰，避免周期性纹理造成远距离误配
    search = np.zeros_like(corr)
    for dy in range(-max_shift, max_shift + 1):
        for dx in range(-max_shift, max_shift + 1):
            search[dy % h, dx % w] = corr[dy % h, dx % w]
    peak = int(np.argmax(search))
    py, px = divmod(peak, w)
    # 相位相关给出的是「reference 相对 moving」的位移，即 f2 需要平移
    # (-dx, -dy) 才能对齐 f1，因此这里取反，返回「把 gray2 移动多少」。
    dy = py if py <= h // 2 else py - h
    dx = px if px <= w // 2 else px - w
    dx, dy = -dx, -dy
    if abs(dx) > max_shift or abs(dy) > max_shift:
        return 0, 0
    return int(dx), int(dy)


# ---------------------------------------------------------------- 自适应阈值


def local_variance(gray: "np.ndarray", win: int = 8) -> "np.ndarray":
    """积分图快速求局部方差（全项目唯一实现）。

    「平坦/无纹理」判定的基础，diff_engine 与 dynamic_region 必须共用
    同一实现与同一阈值，否则两处的平坦区边界会不一致。
    """
    r = max(1, win // 2)
    g = np.pad(gray.astype(np.float32), r, mode="edge")
    k = 2 * r + 1

    def integral(a):
        ii = a.cumsum(0).cumsum(1)
        return np.pad(ii, ((1, 0), (1, 0)))

    def box(ii):
        return ii[k:, k:] - ii[:-k, k:] - ii[k:, :-k] + ii[:-k, :-k]

    s1 = box(integral(g))
    s2 = box(integral(g * g))
    n = float(k * k)
    mean = s1 / n
    return np.maximum(s2 / n - mean * mean, 0.0)


def to_gray_u8(rgb: "np.ndarray") -> "np.ndarray":
    """RGB uint8 → 灰度 uint8（ITU-R BT.601，四舍五入）。

    全项目唯一的灰度转换入口：三处调用点必须用同一套取整规则，否则
    Sobel 边缘阈值与平坦区判定在不同路径下会得到不同结果。
    """
    gray = (rgb[..., 0].astype(np.float32) * 0.299
            + rgb[..., 1].astype(np.float32) * 0.587
            + rgb[..., 2].astype(np.float32) * 0.114)
    return np.clip(np.rint(gray), 0, 255).astype(np.uint8)


def rgb_to_lab_pixels(rgb: "np.ndarray") -> "np.ndarray":
    """uint8 RGB(N,3) 稀疏像素 → float32 Lab(N,3)。

    与 rgb_to_lab 同一流程，用于只对候选像素做转换。
    """
    arr = rgb.astype(np.uint8).reshape(-1, 3)
    lin = _srgb_to_linear(arr).astype(np.float32)
    xyz = lin @ _RGB_TO_XYZ.T
    xyz = xyz / _D65_WHITE
    f = np.where(xyz > _LAB_EPS, np.cbrt(xyz), (_LAB_KAPPA * xyz + 16.0) / 116.0)
    fx, fy, fz = f[:, 0], f[:, 1], f[:, 2]
    lab = np.empty_like(f)
    lab[:, 0] = 116.0 * fy - 16.0
    lab[:, 1] = 500.0 * (fx - fy)
    lab[:, 2] = 200.0 * (fy - fz)
    return lab


def ciede2000_delta_flat(lab1: "np.ndarray", lab2: "np.ndarray") -> "np.ndarray":
    """CIEDE2000，(N,3) 稀疏像素版本，返回 (N,)。与 ciede2000_delta 等价。"""
    L1, a1, b1 = lab1[:, 0], lab1[:, 1], lab1[:, 2]
    L2, a2, b2 = lab2[:, 0], lab2[:, 1], lab2[:, 2]

    C1 = np.sqrt(a1 * a1 + b1 * b1)
    C2 = np.sqrt(a2 * a2 + b2 * b2)
    C_avg = (C1 + C2) * 0.5
    C7 = C_avg ** 7
    G = 0.5 * (1.0 - np.sqrt(C7 / (C7 + 25.0 ** 7)))

    a1p = (1.0 + G) * a1
    a2p = (1.0 + G) * a2
    C1p = np.sqrt(a1p * a1p + b1 * b1)
    C2p = np.sqrt(a2p * a2p + b2 * b2)

    h1p = np.degrees(np.arctan2(b1, a1p)) % 360.0
    h2p = np.degrees(np.arctan2(b2, a2p)) % 360.0
    h1p = np.where(C1p == 0.0, 0.0, h1p)
    h2p = np.where(C2p == 0.0, 0.0, h2p)

    dLp = L2 - L1
    dCp = C2p - C1p

    dhp = h2p - h1p
    dhp = np.where(dhp > 180.0, dhp - 360.0, dhp)
    dhp = np.where(dhp < -180.0, dhp + 360.0, dhp)
    dhp = np.where((C1p * C2p) == 0.0, 0.0, dhp)
    dHp = 2.0 * np.sqrt(C1p * C2p) * np.sin(np.radians(dhp * 0.5))

    Lp_avg = (L1 + L2) * 0.5
    Cp_avg = (C1p + C2p) * 0.5

    hsum = h1p + h2p
    habs = np.abs(h1p - h2p)
    hp_avg = np.where(habs <= 180.0, hsum * 0.5,
                      np.where(hsum < 360.0, (hsum + 360.0) * 0.5,
                               (hsum - 360.0) * 0.5))
    hp_avg = np.where((C1p * C2p) == 0.0, hsum, hp_avg)

    T = (1.0
         - 0.17 * np.cos(np.radians(hp_avg - 30.0))
         + 0.24 * np.cos(np.radians(2.0 * hp_avg))
         + 0.32 * np.cos(np.radians(3.0 * hp_avg + 6.0))
         - 0.20 * np.cos(np.radians(4.0 * hp_avg - 63.0)))

    dtheta = 30.0 * np.exp(-(((hp_avg - 275.0) / 25.0) ** 2))
    Cp7 = Cp_avg ** 7
    RC = 2.0 * np.sqrt(Cp7 / (Cp7 + 25.0 ** 7))
    LT = (Lp_avg - 50.0) ** 2
    SL = 1.0 + (0.015 * LT) / np.sqrt(20.0 + LT)
    SC = 1.0 + 0.045 * Cp_avg
    SH = 1.0 + 0.015 * Cp_avg * T
    RT = -np.sin(np.radians(2.0 * dtheta)) * RC

    tL = dLp / SL
    tC = dCp / SC
    tH = dHp / SH
    return np.sqrt(tL * tL + tC * tC + tH * tH + RT * tC * tH).astype(np.float32)


def sobel_magnitude(gray: "np.ndarray") -> "np.ndarray":
    """Sobel 梯度幅度，float32。用于判断像素是否位于边缘。"""
    g = gray.astype(np.float32)
    gx = np.zeros_like(g)
    gy = np.zeros_like(g)
    gx[:, 1:-1] = g[:, 2:] - g[:, :-2]
    gy[1:-1, :] = g[2:, :] - g[:-2, :]
    return np.sqrt(gx * gx + gy * gy)


def edge_tolerant_mask(
    arr_a: "np.ndarray",
    arr_b: "np.ndarray",
    base_flagged: "np.ndarray",
    tolerance: int,
    radius: int = 1,
    edge_threshold: float = 40.0,
) -> "np.ndarray":
    """边缘容错：消除抗锯齿/亚像素抖动造成的一像素边缘误报。

    抗锯齿边缘在两次截图间会有 1px 级的位置/强度抖动，人眼不可辨，
    但逐像素比较会报差异。判定为「可容忍的边缘误报」需同时满足：

    1. A 与 B 在该处都有明显边缘（双边缘保护）——保证不会把「平坦背景上
       新出现的细线/色块」误当成抖动；真实新增内容只有一侧有边缘，
       因此天然被保护；
    2. 在 ±radius 的位移搜索中，某个非零位移能让差异降到 tolerance 以内
       ——说明这就是同一根边缘的抖动，而非内容变化。

    返回：过滤后的 flagged 掩膜。不做任何新增。

    性能：只对「候选 = 基础差异 ∩ 双边缘」做位移搜索，且用稀疏索引，
    避免在全分辨率上做 9 次整图平移。
    """
    if np is None or tolerance < 0:
        return base_flagged
    if not base_flagged.any():
        return base_flagged

    gray_a = to_gray_u8(arr_a)
    gray_b = to_gray_u8(arr_b)
    both_edge = ((sobel_magnitude(gray_a) > edge_threshold)
                 & (sobel_magnitude(gray_b) > edge_threshold))

    # 候选只需在双边缘处做位移搜索；其余像素一律保留原判
    candidate = base_flagged & both_edge
    if not candidate.any():
        return base_flagged

    # 在候选像素的稀疏索引上计算各方向差异，避免整图平移
    ys, xs = np.nonzero(candidate)
    h, w = base_flagged.shape
    ai_sparse = arr_a[ys, xs].astype(np.int16)          # (N,3)
    orig = np.abs(ai_sparse - arr_b[ys, xs].astype(np.int16)).max(axis=1)

    best = orig
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            if dx == 0 and dy == 0:
                continue
            sx = np.clip(xs + dx, 0, w - 1)
            sy = np.clip(ys + dy, 0, h - 1)
            d = np.abs(ai_sparse - arr_b[sy, sx].astype(np.int16)).max(axis=1)
            best = np.minimum(best, d)

    tolerated_sparse = best <= tolerance
    result = base_flagged.copy()
    result[ys[tolerated_sparse], xs[tolerated_sparse]] = False
    return result


def is_available() -> bool:
    return np is not None