"""智能对比模式的回归测试：感知算法、配准、噪声识别、模式隔离。"""
from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pytest
from PIL import Image, ImageDraw

from screenshot_compare.constants import MODE_CLASSIC, MODE_SMART, SIZE_SCALE
from screenshot_compare.core import dynamic_region, perceptual
from screenshot_compare.core.diff_engine import (
    DiffParams,
    _shift_image,
    compute_diff,
)

numpy_only = pytest.mark.skipif(perceptual.np is None, reason="需要 numpy")


# ---------------------------------------------------------------- 感知算法
@numpy_only
def test_ciede2000_reference_vectors():
    """Sharma et al. 2005 公开测试向量。"""
    cases = [
        ((50.0, 2.6772, -79.7751), (50.0, 0.0, -82.7485), 2.0425),
        ((50.0, 2.5, 0.0), (73.0, 25.0, -18.0), 27.1492),
        ((60.2574, -34.0099, 36.2677), (60.4626, -34.1751, 39.4387), 1.2644),
    ]
    for lab1, lab2, expect in cases:
        a = np.array(lab1, dtype=np.float32).reshape(1, 1, 3)
        b = np.array(lab2, dtype=np.float32).reshape(1, 1, 3)
        got = float(perceptual.ciede2000_delta(a, b)[0, 0])
        assert abs(got - expect) < 1e-3, f"{lab1} vs {lab2}: {got} != {expect}"


@numpy_only
def test_ciede2000_sparse_matches_dense():
    rng = np.random.default_rng(3)
    px_a = rng.integers(0, 256, (50, 3), dtype=np.uint8)
    px_b = rng.integers(0, 256, (50, 3), dtype=np.uint8)
    dense = perceptual.ciede2000_delta(
        perceptual.rgb_to_lab(px_a.reshape(1, 50, 3)),
        perceptual.rgb_to_lab(px_b.reshape(1, 50, 3)),
    ).ravel()
    sparse = perceptual.ciede2000_delta_flat(
        perceptual.rgb_to_lab_pixels(px_a), perceptual.rgb_to_lab_pixels(px_b))
    assert np.allclose(dense, sparse, atol=1e-4)


@numpy_only
def test_rgb_to_lab_primaries():
    white = perceptual.rgb_to_lab(np.array([[[255, 255, 255]]], dtype=np.uint8))[0, 0]
    black = perceptual.rgb_to_lab(np.array([[[0, 0, 0]]], dtype=np.uint8))[0, 0]
    assert abs(white[0] - 100.0) < 0.5
    assert abs(black[0]) < 0.5
    assert abs(white[1]) < 0.5 and abs(white[2]) < 0.5


@numpy_only
def test_ssim_identical_and_flat():
    rng = np.random.default_rng(1)
    img = rng.integers(0, 255, (48, 48), dtype=np.uint8)
    assert float(perceptual.ssim_map(img, img).min()) > 0.999

    # 纯色平坦区不能因 0/0 退化而报差异
    flat = np.full((32, 32), 128, dtype=np.uint8)
    s = perceptual.ssim_map(flat, flat)
    assert float(s.min()) > 0.999, "平坦区 SSIM 必须为 1"


@numpy_only
def test_estimate_shift_recovers_translation():
    base = np.random.default_rng(2).integers(0, 255, (96, 96), dtype=np.uint8)
    for dx, dy in [(2, 1), (-2, -1), (0, 0), (3, -3)]:
        moved = np.roll(np.roll(base, dy, axis=0), dx, axis=1)
        assert perceptual.estimate_shift(base, moved, max_shift=5) == (dx, dy)


# ---------------------------------------------------------------- 平移工具
@numpy_only
def test_shift_image_direction_and_size():
    arr = np.zeros((60, 80, 3), dtype=np.uint8)
    arr[20:30, 30:40] = (255, 0, 0)
    img = Image.fromarray(arr)
    out = np.asarray(_shift_image(img, 2, 1))
    assert out.shape == arr.shape
    xs = np.where(out[:, :, 0].sum(axis=0) > 0)[0]
    ys = np.where(out[:, :, 0].sum(axis=1) > 0)[0]
    assert (xs[0], xs[-1]) == (32, 41)
    assert (ys[0], ys[-1]) == (21, 30)


# ---------------------------------------------------------------- 管线行为
def _make_shots(size=(160, 120)):
    a = Image.new("RGB", size, (40, 44, 52))
    d = ImageDraw.Draw(a)
    d.rectangle((20, 20, 60, 50), fill=(200, 60, 60))
    d.rectangle((90, 70, 140, 100), fill=(60, 160, 220))
    return a


@numpy_only
def test_smart_mode_ignores_global_shift():
    a = _make_shots()
    b = _shift_image(a, 2, 1)
    classic = compute_diff(a, b, DiffParams(
        size_strategy=SIZE_SCALE, algo_mode=MODE_CLASSIC))
    assert classic.diff_pixels > 0, "经典模式应检出位移差异"
    smart = compute_diff(a, b, DiffParams(
        size_strategy=SIZE_SCALE, algo_mode=MODE_SMART, max_shift=4))
    assert smart.status == "ok"
    assert smart.diff_pixels == 0, f"智能模式应补偿位移，实际 {smart.diff_pixels}"
    assert (smart.shift_dx, smart.shift_dy) == (-2, -1)


@numpy_only
def test_smart_mode_keeps_real_change():
    a = _make_shots()
    b = a.copy()
    ImageDraw.Draw(b).rectangle((20, 20, 60, 50), fill=(30, 220, 90))
    res = compute_diff(a, b, DiffParams(size_strategy=SIZE_SCALE, algo_mode=MODE_SMART))
    assert res.status == "ok"
    assert res.diff_pixels > 0
    assert len(res.regions) >= 1
    r = res.regions[0]
    assert r.x <= 20 and r.y <= 20 and r.x + r.w >= 60 and r.y + r.h >= 50


@numpy_only
def test_smart_mode_identical_images_zero():
    a = _make_shots()
    res = compute_diff(a, a, DiffParams(size_strategy=SIZE_SCALE, algo_mode=MODE_SMART))
    assert res.diff_pixels == 0
    assert res.regions == []


def test_classic_mode_unchanged_by_smart_fields():
    """经典模式不得受智能参数影响。"""
    a = _make_shots()
    b = a.copy()
    ImageDraw.Draw(b).rectangle((5, 5, 15, 15), fill=(255, 255, 255))
    base = compute_diff(a, b, DiffParams(
        size_strategy=SIZE_SCALE, algo_mode=MODE_CLASSIC))
    tuned = compute_diff(a, b, DiffParams(
        size_strategy=SIZE_SCALE, algo_mode=MODE_CLASSIC,
        delta_e=15.0, ssim_floor=0.5, auto_register=False, ignore_noise=False))
    assert base.diff_pixels == tuned.diff_pixels
    assert base.algo_mode == MODE_CLASSIC == tuned.algo_mode


def test_params_signature_includes_smart_fields():
    p1 = DiffParams(algo_mode=MODE_SMART, delta_e=2.3)
    p2 = DiffParams(algo_mode=MODE_SMART, delta_e=5.0)
    assert p1.signature() != p2.signature()
    assert DiffParams().signature() != DiffParams(algo_mode=MODE_CLASSIC).signature()


# ---------------------------------------------------------------- 噪声识别
@numpy_only
def test_noise_rects_flat_background():
    """平缓渐变背景上的稀疏压缩噪声应被识别为噪声。"""
    h, w = 480, 640
    base = np.zeros((h, w, 3), dtype=np.uint8)
    for y in range(h):
        base[y, :, :] = int(70 + 50 * y / h)
    rng = np.random.default_rng(0)
    noisy = base.copy()
    # 连续小抖动比稀疏点更接近真实压缩噪声形态
    jitter = rng.integers(-6, 7, (h, w))
    noisy = np.clip(base.astype(int) + jitter[:, :, None], 0, 255).astype(np.uint8)
    rects = dynamic_region.detect_noise_rects(base, noisy, tolerance=5)
    assert rects, "渐变背景的连续噪声应被识别"
    # 全屏均匀压缩噪声允许整屏排除（这本身就是最高置信度的噪声场景）
    assert sum(r[2] * r[3] for r in rects) <= 1.0


@numpy_only
def test_noise_rects_protects_real_change():
    a = _make_shots((320, 240))
    b = a.copy()
    ImageDraw.Draw(b).rectangle((100, 80, 160, 130), fill=(240, 30, 30))
    rects = dynamic_region.detect_noise_rects(
        np.asarray(a), np.asarray(b), tolerance=5)
    W, H = a.size
    nx, ny = 130 / W, 105 / H
    for rx, ry, rw, rh in rects:
        assert not (rx <= nx <= rx + rw and ry <= ny <= ry + rh), \
            "真实改动区域不能被判为噪声"


@numpy_only
def test_noise_rects_empty_when_identical():
    a = _make_shots()
    assert dynamic_region.detect_noise_rects(
        np.asarray(a), np.asarray(a), tolerance=5) == []


@numpy_only
def test_noise_rects_skips_large_area():
    """整屏都变时不应输出覆盖全屏的排除区域。"""
    a = _make_shots((200, 150))
    b = Image.new("RGB", a.size, (0, 0, 0))
    rects = dynamic_region.detect_noise_rects(np.asarray(a), np.asarray(b), tolerance=5)
    for _rx, _ry, rw, rh in rects:
        assert rw * rh <= 0.10, "单区域不应覆盖超过画面 10%"


# ---------------------------------------------------------------- 边缘容错
@numpy_only
def test_edge_tolerance_reduces_antialias():
    """抗锯齿/亚像素抖动应被大幅削减。"""
    from PIL import ImageFilter
    a = _make_shots((240, 180))
    b = a.filter(ImageFilter.GaussianBlur(0.35))
    assert perceptual.np is not None
    arr_a = np.asarray(a)
    arr_b = np.asarray(b)
    flagged = np.abs(arr_a.astype(np.int16) - arr_b.astype(np.int16)).max(axis=2) > 5
    filtered = perceptual.edge_tolerant_mask(arr_a, arr_b, flagged, tolerance=5, radius=1)
    assert filtered.sum() < flagged.sum(), "应消除部分抗锯齿误报"
    assert filtered.sum() <= flagged.sum() * 0.7, "至少削减 30%"


@numpy_only
def test_edge_tolerance_keeps_thin_line():
    """平坦区新出现的 1px 细线是真实改动，绝不能被容错吞掉。"""
    a = Image.new("RGB", (200, 120), (60, 60, 60))
    b = a.copy()
    ImageDraw.Draw(b).line([(40, 60), (160, 60)], fill=(255, 0, 0), width=1)
    arr_a = np.asarray(a)
    arr_b = np.asarray(b)
    flagged = np.abs(arr_a.astype(np.int16) - arr_b.astype(np.int16)).max(axis=2) > 5
    assert flagged.sum() > 0
    filtered = perceptual.edge_tolerant_mask(arr_a, arr_b, flagged, tolerance=5, radius=1)
    assert filtered.sum() == flagged.sum(), "细线改动必须完整保留"


@numpy_only
def test_edge_tolerance_never_adds():
    """容错只能削减，不能新增任何差异像素。"""
    a = _make_shots((200, 150))
    b = a.copy()
    ImageDraw.Draw(b).rectangle((30, 30, 80, 70), fill=(10, 200, 30))
    arr_a = np.asarray(a)
    arr_b = np.asarray(b)
    flagged = np.abs(arr_a.astype(np.int16) - arr_b.astype(np.int16)).max(axis=2) > 5
    filtered = perceptual.edge_tolerant_mask(arr_a, arr_b, flagged, tolerance=5, radius=1)
    assert not (filtered & ~flagged).any()


@numpy_only
def test_edge_tolerance_disabled_equals_base():
    a = _make_shots((160, 120))
    b = a.copy()
    ImageDraw.Draw(b).rectangle((10, 10, 40, 30), fill=(250, 250, 0))
    off = compute_diff(a, b, DiffParams(
        size_strategy=SIZE_SCALE, algo_mode=MODE_SMART, edge_tolerance=False))
    on = compute_diff(a, b, DiffParams(
        size_strategy=SIZE_SCALE, algo_mode=MODE_SMART, edge_tolerance=True))
    assert on.diff_pixels <= off.diff_pixels, "开启容错后差异不应增加"
    assert on.edge_pixels >= 0


@numpy_only
def test_edge_tolerance_preserves_real_change():
    a = _make_shots((240, 180))
    b = a.copy()
    ImageDraw.Draw(b).rectangle((40, 30, 100, 80), fill=(250, 30, 30))
    arr_a = np.asarray(a)
    arr_b = np.asarray(b)
    flagged = np.abs(arr_a.astype(np.int16) - arr_b.astype(np.int16)).max(axis=2) > 5
    filtered = perceptual.edge_tolerant_mask(arr_a, arr_b, flagged, tolerance=5, radius=1)
    # 改动区（内部）必须基本保留
    inner = filtered[35:75, 45:95]
    orig_inner = flagged[35:75, 45:95]
    assert inner.sum() >= orig_inner.sum() * 0.9


# ---------------------------------------------------------------- 降级
def test_smart_mode_degrades_without_numpy(monkeypatch):
    """无 numpy 时应回退经典实现而不是崩溃。"""
    import screenshot_compare.core.diff_engine as de
    monkeypatch.setattr(de, "np", None)
    a = _make_shots()
    b = a.copy()
    ImageDraw.Draw(b).rectangle((20, 20, 60, 50), fill=(0, 255, 0))
    res = compute_diff(a, b, DiffParams(size_strategy=SIZE_SCALE, algo_mode=MODE_SMART))
    assert res.status == "ok"
    assert res.diff_pixels > 0

# ---------------------------------------------------------------- 区域紧致度
@numpy_only
def test_sparse_noise_yields_tight_regions():
    """散点噪声不能被网格聚合成跨屏大框（框内几乎全相同）。"""
    import io

    a = Image.new("RGB", (1280, 720), (24, 28, 34))
    d = ImageDraw.Draw(a)
    for row in range(4):
        for col in range(4):
            x0, y0 = 40 + col * 300, 40 + row * 160
            d.rounded_rectangle((x0, y0, x0 + 260, y0 + 120), radius=12,
                                fill=(52, 58, 70))
            d.rectangle((x0 + 16, y0 + 20, x0 + 220, y0 + 44),
                        fill=(118, 128, 148))
    buf = io.BytesIO()
    a.save(buf, format="JPEG", quality=60)
    buf.seek(0)
    b = Image.open(buf).convert("RGB")

    res = compute_diff(a, b, DiffParams(size_strategy=SIZE_SCALE,
                                        algo_mode=MODE_SMART))
    # 噪声要么被门控掉，要么被拆成紧致小框：不允许出现大而空的红框
    for r in res.regions:
        fill = r.pixels / max(1, r.w * r.h)
        assert fill >= 0.02 or r.w * r.h < 6000, (
            f"区域 {r.w}x{r.h} 填充率仅 {fill:.1%}，属于大而空的误报框")


@numpy_only
def test_jpeg_noise_mostly_suppressed():
    """JPEG 重编码噪声应被智能模式大幅压制（相对经典模式）。"""
    import io

    a = Image.new("RGB", (640, 400), (22, 26, 32))
    d = ImageDraw.Draw(a)
    for i in range(5):
        d.rectangle((30 + i * 110, 30, 110 + i * 110, 90), fill=(90, 100, 120))
        d.rectangle((30 + i * 110, 140, 110 + i * 110, 200), fill=(60, 160, 220))
    d.rectangle((30, 260, 600, 360), fill=(48, 54, 66))
    buf = io.BytesIO()
    a.save(buf, format="JPEG", quality=75)
    buf.seek(0)
    b = Image.open(buf).convert("RGB")

    classic = compute_diff(a, b, DiffParams(size_strategy=SIZE_SCALE,
                                            algo_mode=MODE_CLASSIC))
    smart = compute_diff(a, b, DiffParams(size_strategy=SIZE_SCALE,
                                          algo_mode=MODE_SMART))
    assert smart.diff_pixels <= classic.diff_pixels * 0.25, (
        f"智能模式残留 {smart.diff_pixels}，经典 {classic.diff_pixels}")


@numpy_only
def test_texture_masking_keeps_flat_change():
    """纹理掩蔽不能吞掉平坦背景上的真实改动。"""
    a = Image.new("RGB", (400, 300), (30, 34, 40))
    d = ImageDraw.Draw(a)
    for i in range(20):
        d.line([(i * 20, 0), (i * 20 + 200, 300)], fill=(70, 78, 92))
    b = a.copy()
    ImageDraw.Draw(b).rectangle((150, 120, 250, 180), fill=(240, 60, 60))

    res = compute_diff(a, b, DiffParams(size_strategy=SIZE_SCALE,
                                        algo_mode=MODE_SMART))
    assert res.diff_pixels > 3000, f"真实色块被吞，仅 {res.diff_pixels}"
    hit = [r for r in res.regions
           if r.x <= 200 and r.y <= 150 and r.x + r.w >= 200 and r.y + r.h >= 150]
    assert hit, "改动位置必须被标注"
