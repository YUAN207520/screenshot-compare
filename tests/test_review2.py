"""第二轮全量质量审查的修复点回归测试。

覆盖：Pillow LUT 与原 lambda 等价、配置原子写与容错、扁平索引与 LRU 缓存。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

os.environ["SC_SETTINGS_ORG"] = "ScreenshotCompareTest"
os.environ["SC_SETTINGS_APP"] = "Review2"
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image, ImageChops, ImageDraw  # noqa: E402

from screenshot_compare.config import ProjectData  # noqa: E402
from screenshot_compare.core import diff_engine  # noqa: E402


# ------------------------------------------------------------------ LUT
def _reference_mask(a, b, tolerance):
    """审查前的 lambda 实现，作为对照基准。"""
    diff = ImageChops.difference(a, b)
    r, g, bl = diff.split()
    max_diff = ImageChops.lighter(ImageChops.lighter(r, g), bl)
    return max_diff.point(lambda v: 255 if v > tolerance else 0), max_diff


def test_threshold_lut_matches_lambda():
    a = Image.new("RGB", (32, 32), (0, 0, 0))
    b = a.copy()
    px = b.load()
    for y in range(32):
        for x in range(32):
            px[x, y] = (x * 8 % 256, y * 8 % 256, (x * y) % 256)
    for tol in (0, 1, 5, 16, 255):
        got_mask, got_mag, got_count = diff_engine._mask_from_pillow(a, b, tol)
        exp_mask, exp_mag = _reference_mask(a, b, tol)
        assert got_mask.tobytes() == exp_mask.tobytes(), f"mask mismatch tol={tol}"
        assert got_mag.tobytes() == exp_mag.tobytes(), f"mag mismatch tol={tol}"
        assert got_count == exp_mask.histogram()[255], f"count mismatch tol={tol}"


def test_binary_and_edge_luts_are_256_entries():
    assert len(diff_engine._BINARY_LUT) == 256
    assert len(diff_engine._EDGE_LUT) == 256
    assert diff_engine._BINARY_LUT[0] == 0 and diff_engine._BINARY_LUT[1] == 255
    assert diff_engine._EDGE_LUT[0] == 0 and diff_engine._EDGE_LUT[7] == 210


def test_alpha_lut_cached_and_correct():
    lut_a = diff_engine._alpha_lut(128)
    assert lut_a[0] == 0 and lut_a[255] == 128
    assert diff_engine._alpha_lut(128) is lut_a, "同一 alpha 应复用缓存"


def test_cells_from_mask_small_image():
    """小于 GRID 的图片也要正常出网格，不能除零或空矩阵。"""
    mask = Image.new("L", (5, 3), 255)
    cells, gw, gh = diff_engine._cells_from_mask(mask)
    assert gw == 1 and gh == 1
    assert cells == [[1]]


def test_cells_from_mask_binary_lut_path():
    mask = Image.new("L", (40, 40), 0)
    ImageDraw.Draw(mask).rectangle((0, 0, 15, 15), fill=200)
    cells, gw, gh = diff_engine._cells_from_mask(mask)
    assert len(cells) == gh and all(len(row) == gw for row in cells)
    assert cells[0][0] == 1, "左上网格有差异"
    assert cells[-1][-1] == 0, "右下网格无差异"


# ------------------------------------------------------------------ 配置
def test_project_from_dict_tolerates_garbage():
    data = {
        "version": "0.0.0",
        "a_dir": 123,  # 应为 str
        "global_ignore": ["bad", [1, 2], [1, 2, 3, 4], {"x": 1}, [None, 1, 2, 3]],
        "per_image_ignore": {"a.png": "nope", "b.png": [[1, 2, 3, 4]]},
        "tolerance": None,
        "size_strategy": None,
    }
    proj = ProjectData.from_dict(data)
    assert proj.a_dir == "123"
    assert proj.global_ignore == [(1.0, 2.0, 3.0, 4.0)]
    assert proj.per_image_ignore["a.png"] == []
    assert proj.per_image_ignore["b.png"] == [(1.0, 2.0, 3.0, 4.0)]
    assert isinstance(proj.tolerance, int)


def test_project_from_dict_non_dict_per_image():
    proj = ProjectData.from_dict({"per_image_ignore": "garbage"})
    assert proj.per_image_ignore == {}
    proj2 = ProjectData.from_dict({})
    assert proj2.global_ignore == [] and proj2.per_image_ignore == {}


def test_project_save_is_atomic_and_roundtrips():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "project.json")
        proj = ProjectData()
        proj.a_dir = "D:/shots/A"
        proj.b_dir = "D:/shots/B"
        proj.global_ignore = [(1.0, 2.0, 30.0, 40.0)]
        proj.save(path)
        assert os.path.isfile(path)
        assert not os.path.exists(path + ".tmp"), "临时文件应已重命名"
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        assert raw["a_dir"] == "D:/shots/A"
        loaded = ProjectData.from_dict(raw)
        assert loaded.a_dir == "D:/shots/A"
        assert loaded.b_dir == "D:/shots/B"
        assert loaded.global_ignore == [(1.0, 2.0, 30.0, 40.0)]


def test_project_save_failure_cleans_tmp():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "no_such_dir", "project.json")
        proj = ProjectData()
        try:
            proj.save(path)
        except OSError:
            pass
        assert not os.path.exists(path + ".tmp")


# ------------------------------------------------------------------ 缩略图缓存
def test_thumb_cache_lru_eviction():
    """触达真实 PairListPanel 的缩略图缓存淘汰逻辑。"""
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication

    from screenshot_compare.ui.pair_list import PairListPanel

    app = QApplication.instance() or QApplication([])  # noqa: F841  必须持有引用
    panel = PairListPanel()
    limit = PairListPanel.THUMB_CACHE_LIMIT
    # 缓存总量小于上限：全部保留
    for i in range(limit - 1):
        panel._on_thumb_ready(f"/tmp/k{i}.png", 1, QImage(1, 1, QImage.Format_RGB32))
    assert len(panel._thumb_cache) == limit - 1

    # 访问第一项使其变为「最近使用」
    first_key = ("/tmp/k0.png", 1, panel._thumb_size)
    panel._thumb_cache.move_to_end(first_key)

    # 再塞 2 项，触发淘汰：应淘汰次旧项(k1)，而不是刚访问过的 k0
    for i in range(2):
        panel._on_thumb_ready(f"/tmp/x{i}.png", 1, QImage(1, 1, QImage.Format_RGB32))
    assert len(panel._thumb_cache) == limit
    assert first_key in panel._thumb_cache, "刚访问过的项不应被淘汰"
    assert ("/tmp/k1.png", 1, panel._thumb_size) not in panel._thumb_cache

    # 解码失败不永久拉黑：超限后集合会被清空重来
    for i in range(limit + 5):
        panel._on_thumb_ready(f"/tmp/bad{i}.png", 1, None)
    assert len(panel._thumb_failed) <= limit


if __name__ == "__main__":
    sys.exit(__import__("pytest").main(["-v", __file__]))