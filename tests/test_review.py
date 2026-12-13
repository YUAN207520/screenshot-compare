"""细节审查后的回归验证：关键行为全量自检。"""
import os
import sys
import tempfile

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
# 隔离 QSettings，避免测试污染用户真实注册表
os.environ['SC_SETTINGS_ORG'] = 'ScreenshotCompareTest'
os.environ['SC_SETTINGS_APP'] = 'Review'

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pytest
from PIL import Image

from screenshot_compare.core.diff_engine import DiffParams, compute_diff
from screenshot_compare.core.exporter import (
    ExportItem,
    ExportOptions,
    _csv_row,
    export_batch,
)
from screenshot_compare.core.image_loader import ImageItem, ImagePair, build_pairs


# 1. 非 RGB 模式不再崩溃
@pytest.mark.parametrize("mode", ["L", "P", "CMYK"])
def test_non_rgb_modes_compare_ok(mode):
    r = compute_diff(Image.new(mode, (80, 60), 0),
                     Image.new(mode, (80, 60), 255), DiffParams())
    assert r.status == "ok"


# 2. 小图能检出区域
def test_tiny_image_region():
    a = Image.new('RGB', (8, 8), (0, 0, 0))
    b = Image.new('RGB', (8, 8), (255, 255, 255))
    r = compute_diff(a, b, DiffParams())
    assert len(r.regions) == 1
    assert r.regions[0].as_rect() == (0, 0, 8, 8)


# 3. 非整除尺寸
def test_non_divisible_region_size():
    a = Image.new('RGB', (1000, 713), (0, 0, 0))
    b = a.copy()
    b.paste((255, 0, 0), (900, 600, 1000, 713))
    r = compute_diff(a, b, DiffParams())
    assert len(r.regions) == 1
    assert r.regions[0].w == 100


def _simple_diff():
    a = Image.new('RGB', (40, 30), (0, 0, 0))
    b = a.copy()
    b.paste((255, 0, 0), (10, 10, 20, 20))
    return a, b, compute_diff(a, b, DiffParams())


# 4. 导出名清洗
def test_export_name_sanitized():
    a, b, r = _simple_diff()
    dn = 'Home.png  \u21c4  home.png'
    items = [ExportItem(dn, 'ok', r, a, b, stem='Home')]
    with tempfile.TemporaryDirectory() as d:
        s = export_batch(items, d, ExportOptions(only_diff=False), DiffParams())
        name = os.path.basename(s.exported[0])
        assert '\u21c4' not in name and ' ' not in name


# 5. 同批重名去重
def test_export_duplicate_stems_deduped():
    a, b, r = _simple_diff()
    items = [ExportItem('x', 'ok', r, a, b, stem='same'),
             ExportItem('y', 'ok', r, a, b, stem='same')]
    with tempfile.TemporaryDirectory() as d:
        s = export_batch(items, d, ExportOptions(only_diff=False), DiffParams())
        names = [os.path.basename(p) for p in s.exported if p.endswith('_diff.png')]
        assert len(set(names)) == 2


# 5b. Windows 保留名不直接落盘
def test_export_reserved_name_prefixed():
    a, b, r = _simple_diff()
    items = [ExportItem('x', 'ok', r, a, b, stem='con')]
    with tempfile.TemporaryDirectory() as d:
        s = export_batch(items, d, ExportOptions(only_diff=False), DiffParams())
        name = os.path.basename(s.exported[0])
        assert name.startswith('_con'), name


# 5c. 每配对独立参数生效（per-image 忽略区域）
def test_export_uses_per_item_params():
    a, b, r = _simple_diff()
    # 忽略整个差异区域：该 item 的参数应生效，导出的差异图应为空差异
    ignore = [(0.0, 0.0, 1.0, 1.0)]
    items = [ExportItem('x', 'ok', r, a, b, stem='x',
                        params=DiffParams(ignore_rects=ignore))]
    with tempfile.TemporaryDirectory() as d:
        s = export_batch(items, d, ExportOptions(only_diff=False, export_csv=True),
                         DiffParams())
        # 差异像素列应反映该 item 自己的参数（全忽略 → 0）
        csv_path = [p for p in s.exported if p.endswith('.csv')][0]
        with open(csv_path, encoding='utf-8-sig') as f:
            content = f.read()
        assert ',0,' in content or '0.0000' in content


# 6. mismatch 项 CSV 不误报对齐尺寸
def test_csv_mismatch_no_fake_aligned_size():
    a = Image.new('RGB', (40, 30), (0, 0, 0))
    mis = compute_diff(a, Image.new('RGB', (10, 10)), DiffParams(size_strategy='mismatch'))
    row = _csv_row(ExportItem('m', 'mismatch', mis), DiffParams(), 'ok')
    assert row['对齐尺寸'] == '—'
    assert row['差异像素'] == '—'


# 7. export_stem 语义
def test_export_stem_basic():
    p = ImagePair(a=ImageItem('t/A/Home.png'), b=ImageItem('t/B/home.png'), key='home')
    assert p.export_stem == 'Home'


def test_export_stem_multi_index():
    p2 = build_pairs([ImageItem('t/A/h.png'), ImageItem('t/A/s/h.png')],
                     [ImageItem('t/B/h.png')])[1]
    assert p2.export_stem == 'h_2'