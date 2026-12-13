"""端到端测试：导入 → 配对 → 对比 → 模式切换 → 忽略区域 → 导出。

以 offscreen 方式运行，不弹窗口。
用法：
    QT_QPA_PLATFORM=offscreen python tests/test_e2e.py
"""
from __future__ import annotations

import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# 隔离 QSettings：测试绝不能写进用户真实注册表（曾把临时夹具目录
# 写成「上次打开的 A/B 目录」，导致软件默认路径被污染）。
os.environ["SC_SETTINGS_ORG"] = "ScreenshotCompareTest"
os.environ["SC_SETTINGS_APP"] = "E2E"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from screenshot_compare.config import ProjectData, apply_app_style
from screenshot_compare.constants import SIZE_MISMATCH, SIZE_SCALE
from screenshot_compare.core.diff_engine import DiffParams, compute_diff
from screenshot_compare.core.exporter import ExportItem, ExportOptions, export_batch
from screenshot_compare.core.image_loader import (
    build_pairs,
    find_unmatched_a,
    load_rgb,
    scan_images,
)
from screenshot_compare.ui.compare_workspace import MODE_BLINK, MODE_DIFF, MODE_OVERLAY, MODE_SIDE
from screenshot_compare.ui.main_window import MainWindow


def _build_fixture() -> tuple:
    """生成一份独立的测试数据，避免依赖（并污染）testdata 目录。"""
    from PIL import Image, ImageDraw

    root = tempfile.mkdtemp(prefix="mcmp_fixture_")
    a_dir = os.path.join(root, "A")
    b_dir = os.path.join(root, "B")
    os.makedirs(a_dir)
    os.makedirs(b_dir)

    def base_page(title_color, blocks):
        img = Image.new("RGB", (1280, 720), (30, 30, 40))
        d = ImageDraw.Draw(img)
        d.rectangle((40, 30, 1240, 120), fill=title_color)   # 标题栏
        for box, color in blocks:
            d.rectangle(box, fill=color)
        return img

    blocks = [((80, 200, 400, 420), (60, 90, 140)),
              ((480, 200, 800, 420), (90, 140, 60)),
              ((880, 200, 1200, 420), (140, 60, 90)),
              ((80, 480, 1200, 660), (50, 50, 70))]

    # home：标题栏 + 色块有差异（覆盖忽略矩形 0.4,0.05,0.3,0.15）
    a_home = base_page((40, 40, 60), blocks)
    ImageDraw.Draw(a_home).rectangle((520, 45, 900, 105), fill=(210, 120, 60))
    b_home = base_page((40, 40, 60), blocks)
    ImageDraw.Draw(b_home).rectangle((520, 45, 900, 105), fill=(60, 190, 120))
    ImageDraw.Draw(b_home).rectangle((100, 250, 380, 400), fill=(230, 90, 80))
    a_home.save(os.path.join(a_dir, "home.png"))
    b_home.save(os.path.join(b_dir, "home.png"))

    # media：仅一块小差异
    a_media = base_page((40, 40, 60), blocks)
    b_media = base_page((40, 40, 60), blocks)
    ImageDraw.Draw(b_media).rectangle((900, 320, 1080, 480), fill=(250, 200, 40))
    a_media.save(os.path.join(a_dir, "media.png"))
    b_media.save(os.path.join(b_dir, "media.png"))

    # settings：内容完全一致
    a_set = base_page((40, 40, 60), blocks)
    a_set.save(os.path.join(a_dir, "settings.png"))
    a_set.save(os.path.join(b_dir, "settings.png"))

    # pending_nav：只有 A（用于 ADB 待截图目标）
    base_page((40, 40, 60), blocks).save(os.path.join(a_dir, "pending_nav.png"))

    # extra_page：只有 B
    base_page((40, 40, 60), blocks).save(os.path.join(b_dir, "extra_page.png"))

    return a_dir, b_dir


A_DIR, B_DIR = _build_fixture()

failures = []


def check(cond, msg):
    if cond:
        print(f"  [PASS] {msg}")
    else:
        print(f"  [FAIL] {msg}")
        failures.append(msg)


def process_events(ms=300):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait_until(cond, timeout=15000, interval=50):
    import time
    start = time.time()
    while time.time() - start < timeout / 1000:
        if cond():
            return True
        process_events(interval)
    return cond()


def test_pairing():
    print("\n== 配对逻辑 ==")
    items_a = scan_images(A_DIR)
    items_b = scan_images(B_DIR)
    check(len(items_a) == 4, f"A 组扫描到 4 张（实际 {len(items_a)}）")
    check(len(items_b) == 4, f"B 组扫描到 4 张（实际 {len(items_b)}）")
    pairs = build_pairs(items_a, items_b)
    matched = [p for p in pairs if p.is_comparable]
    check(len(matched) == 3, f"匹配到 3 对（实际 {len(matched)}）")
    unmatched_a = find_unmatched_a(pairs)
    check(len(unmatched_a) == 1 and unmatched_a[0].stem == "pending_nav",
          "未匹配的 A 组为 pending_nav")
    # 大小写无关
    from screenshot_compare.core.image_loader import ImageItem, match_key
    check(match_key("  Home ") == match_key("home"), "配对键忽略大小写和空格")
    # 不同扩展名可配对
    p2 = build_pairs([ImageItem(os.path.join(A_DIR, "home.png"))],
                     [ImageItem(os.path.join(B_DIR, "home.png"))])
    check(p2[0].is_comparable, "同名不同目录可配对")


def test_diff_accuracy():
    print("\n== 差异计算精度 ==")
    a = load_rgb(os.path.join(A_DIR, "home.png"))
    b = load_rgb(os.path.join(B_DIR, "home.png"))
    res = compute_diff(a, b, DiffParams(tolerance=10))
    check(res.status == "ok", "状态 ok")
    check(res.has_diff, f"检出差异（{res.diff_pixels} px，{res.ratio:.3f}%）")
    check(len(res.regions) >= 1, f"检出至少 1 个区域（实际 {len(res.regions)}）")
    # 完全一致
    res_same = compute_diff(a, a.copy(), DiffParams(tolerance=10))
    check(res_same.diff_pixels == 0, "相同图片差异为 0")
    # 忽略覆盖全部差异
    full_ignore = DiffParams(tolerance=10, ignore_rects=[(0.0, 0.0, 1.0, 1.0)])
    res_ign = compute_diff(a, b, full_ignore)
    check(res_ign.diff_pixels == 0, "全图忽略后差异为 0")
    # 容差影响
    res_tol = compute_diff(a, b, DiffParams(tolerance=255))
    check(res_tol.diff_pixels == 0, "容差 255 时无差异")
    # 尺寸策略
    small = a.resize((640, 360))
    r_scale = compute_diff(a, small, DiffParams(size_strategy=SIZE_SCALE))
    check(r_scale.status == "ok" and r_scale.width == 1280,
          "scale 策略输出 A 尺寸")
    r_mis = compute_diff(a, small, DiffParams(size_strategy=SIZE_MISMATCH))
    check(r_mis.status == "mismatch", "mismatch 策略标记尺寸不一致")


def test_export():
    print("\n== 批量导出 ==")
    a = load_rgb(os.path.join(A_DIR, "home.png"))
    b = load_rgb(os.path.join(B_DIR, "home.png"))
    res = compute_diff(a, b, DiffParams(tolerance=10))
    out_dir = tempfile.mkdtemp()
    items = [
        ExportItem(name="home.png", status="ok", result=res, image_a=a, image_b=b),
        ExportItem(name="same.png", status="ok",
                   result=compute_diff(a, a.copy(), DiffParams()), image_a=a, image_b=a),
    ]
    summary = export_batch(items, out_dir, ExportOptions(
        export_heat=True, export_side=True, only_diff=True), DiffParams())
    check(len(summary.skipped) == 1, "只导出差异项时跳过一致项")
    check(os.path.isfile(os.path.join(out_dir, "report.csv")), "生成 CSV 报告")
    check(os.path.isdir(os.path.join(out_dir, "diff")), "生成 diff 目录")
    check(os.path.isdir(os.path.join(out_dir, "heat")), "生成 heat 目录")
    check(os.path.isdir(os.path.join(out_dir, "side")), "生成 side 目录")
    diff_files = os.listdir(os.path.join(out_dir, "diff"))
    check(len(diff_files) == 1, f"diff 目录 1 个文件（实际 {diff_files}）")
    report = open(os.path.join(out_dir, "report.csv"), encoding="utf-8-sig").read()
    check("home.png" in report and "same.png" in report, "CSV 包含全部配对")


def test_export_only_diff_keeps_abnormal():
    """only_diff 必须保留缺失/异常配对，只跳过「正常且无差异」的项。"""
    print("\n== 导出：仅差异模式保留异常项 ==")
    a = load_rgb(os.path.join(A_DIR, "home.png"))
    out_dir = tempfile.mkdtemp()
    items = [
        # B 缺失：result 为 None，但必须导出（让用户看到该问题）
        ExportItem(name="only_a.png", status="unmatched_a", result=None,
                   image_a=a, image_b=None),
        # 尺寸不一致：mismatch 状态，结果存在但不可比
        ExportItem(name="size_bad.png", status="mismatch",
                   result=compute_diff(a, a.resize((a.width // 2, a.height // 2)),
                                       DiffParams(size_strategy=SIZE_MISMATCH)),
                   image_a=a, image_b=a),
        # 正常且完全一致：唯一应被跳过的项
        ExportItem(name="identical.png", status="ok",
                   result=compute_diff(a, a.copy(), DiffParams()), image_a=a, image_b=a),
    ]
    summary = export_batch(items, out_dir, ExportOptions(
        export_heat=False, export_side=False, only_diff=True), DiffParams())
    check(len(summary.skipped) == 1, f"仅跳过 1 项一致图（实际 {len(summary.skipped)}）")
    check(summary.skipped[0] == "identical.png",
          f"被跳过的是一致图（实际 {summary.skipped}）")
    diff_files = sorted(os.listdir(os.path.join(out_dir, "diff")))
    check(any("only_a" in f for f in diff_files), "B 缺失的配对也导出了标注图")
    check(any("size_bad" in f for f in diff_files), "尺寸不一致的配对也导出了标注图")
    check(not any("identical" in f for f in diff_files), "一致图未导出")


def test_ui_flow():
    print("\n== UI 全流程 ==")
    app = QApplication.instance() or QApplication(sys.argv)
    apply_app_style(app)
    win = MainWindow()
    win.show()
    process_events(200)

    win._set_group_dir("a", A_DIR)
    win._set_group_dir("b", B_DIR)
    win._rebuild_pairs()
    check(len(win._pairs) == 5, f"UI 配对 5 项（实际 {len(win._pairs)}）")

    win.start_compare(full=True)
    ok = wait_until(lambda: not win._runner.running and len(win._result_cache) >= 3, 20000)
    check(ok, f"后台对比完成，{len(win._result_cache)} 个结果")
    res_home = [r for i, r in win._result_cache.items()
                if r is not None and win._pairs[i].a and win._pairs[i].a.stem == "home"]
    check(bool(res_home) and res_home[0].has_diff, "home 对检出差异")

    # 选中 home 后切模式
    home_idx = next(i for i, p in enumerate(win._pairs)
                    if p.a and p.a.stem == "home")
    win._pair_panel.select_pair(home_idx)
    process_events(400)
    check(win._current_index == home_idx, "列表选中 home")

    for mode in (MODE_OVERLAY, MODE_DIFF, MODE_BLINK, MODE_SIDE):
        win._workspace.set_mode(mode)
        process_events(200)
        check(win._workspace.mode == mode, f"切换到 {mode} 模式")
    win._workspace.set_mode(MODE_DIFF)

    # 忽略区域：覆盖 home 时间戳区域
    pair = win._pairs[home_idx]
    before = win._result_cache[home_idx].diff_pixels
    win._project.per_image_ignore[pair.ignore_key()] = [(0.4, 0.05, 0.3, 0.15)]
    win._recompare_current()
    # 重算走后台 runner，耗时随图片大小与算法模式浮动，固定等待不可靠
    wait_until(lambda: (win._result_cache.get(home_idx) is not None
                        and win._result_cache.get(home_idx).diff_pixels != before), 20000)
    after = win._result_cache[home_idx].diff_pixels
    check(after < before, f"单图忽略后差异减少（{before} → {after}）")

    # 容差调整 + 防抖重算（容差已移到设置对话框，直接走内部接口）
    win._on_tolerance_changed(40)
    process_events(800)
    check(win._tolerance == 40, "容差已更新")

    # 导出
    out_dir = tempfile.mkdtemp()
    win._settings.set(win._settings.KEY_EXPORT_DIR, out_dir)
    params = win._current_global_params()
    items = [ExportItem(name=p.display_name, status="ok",
                        result=win._result_cache.get(i),
                        image_a=load_rgb(p.a.path) if p.a else None,
                        image_b=load_rgb(p.b.path) if p.b else None)
             for i, p in enumerate(win._pairs)]
    summary = export_batch(items, out_dir, ExportOptions(only_diff=False), params)
    check(summary.total > 0, f"UI 数据导出 {summary.total} 个文件")

    # 项目保存/加载（容差上限 64，超出会被 clamp 回落）
    proj_path = os.path.join(tempfile.mkdtemp(), "t.mcmp")
    win._project.tolerance = 48
    win._project.save(proj_path)
    loaded = ProjectData.load(proj_path)
    check(loaded.tolerance == 48 and loaded.a_dir == A_DIR, "项目保存/加载往返一致")

    win.close()
    process_events(200)
    check(True, "窗口关闭无崩溃")


def test_adb_dialog():
    print("\n== ADB 对话框（无设备交互） ==")
    from screenshot_compare.config import find_adb
    from screenshot_compare.ui.adb_dialog import AdbShotDialog
    QApplication.instance() or QApplication(sys.argv)
    with tempfile.TemporaryDirectory() as save_dir:
        dlg = AdbShotDialog(
            adb_path=find_adb(),
            save_dir=save_dir,
            targets=[i for i in scan_images(A_DIR) if i.stem == "pending_nav"],
        )
        dlg.show()
        process_events(300)
        check(dlg._name_box.count() >= 1, "ADB 对话框列出待截图目标")
        check(dlg._name_box.currentText().endswith("pending_nav.png"),
              f"目标为 pending_nav（实际 {dlg._name_box.currentText()}）")
        dlg.close()
        process_events(100)


def main():
    if not os.path.isdir(A_DIR):
        print("缺少 testdata，请先生成测试数据")
        return 2
    test_pairing()
    test_diff_accuracy()
    test_export()
    test_export_only_diff_keeps_abnormal()
    test_ui_flow()
    test_adb_dialog()
    print("\n" + "=" * 60)
    if failures:
        print(f"失败 {len(failures)} 项：")
        for f in failures:
            print("  -", f)
        return 1
    print("全部测试通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())