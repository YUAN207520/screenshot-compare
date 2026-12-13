"""批量导出差异图与 CSV 报告。"""
from __future__ import annotations

import csv
import os
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence

from PIL import Image

from ..constants import ALGO_MODE_LABELS, SIZE_STRATEGY_LABELS
from .diff_engine import DiffParams, DiffResult, render_annotated, render_heat, render_side_by_side


@dataclass
class ExportOptions:
    export_annotated: bool = True
    export_heat: bool = False
    export_side: bool = False
    export_csv: bool = True
    only_diff: bool = True
    draw_boxes: bool = True


@dataclass
class ExportItem:
    """一条导出记录；result 为 None 表示未计算/未匹配。"""

    name: str
    status: str
    result: Optional[DiffResult] = None
    image_a: Optional[object] = None
    image_b: Optional[object] = None
    # 落盘文件名主干；为空时回退到 name
    stem: str = ""
    # 该配对自己的对比参数（含 per-image 忽略区域）；为 None 时回退到
    # export_batch 的全局 params
    params: Optional[DiffParams] = None


@dataclass
class ExportSummary:
    exported: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.exported)


_ILLEGAL_CHARS = '<>:"/\\|?*'
# Windows 下额外需清洗的字符：控制字符与全角/特殊符号
_ILLEGAL_EXTRA = "".join(chr(c) for c in range(32))
# Windows 设备保留名：直接作为文件名会失败或产生异常行为
_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def _safe_stem(name: str) -> str:
    """把配对显示名转成可安全落盘的文件名主干。"""
    base = os.path.splitext(name.strip())[0]
    for ch in _ILLEGAL_CHARS + _ILLEGAL_EXTRA:
        base = base.replace(ch, "_")
    # 合并连续空白并转成下划线；去掉 Windows 不允许作尾部的点
    base = "_".join(base.split())
    base = base.rstrip(". ")
    base = base[:120] or "image"
    if base.lower() in _RESERVED_NAMES:
        base = "_" + base
    return base


def _atomic_save_image(img: "Image.Image", path: str) -> None:
    """先写临时文件再替换，避免导出中途失败留下半截 PNG。"""
    tmp = f"{path}.tmp.png"   # 保留 .png，PIL 才能按扩展名选格式
    try:
        img.save(tmp, format="PNG")
        os.replace(tmp, path)
    except BaseException:
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def export_batch(
    items: Sequence[ExportItem],
    out_dir: str,
    options: ExportOptions,
    params: DiffParams,
    progress: Optional[Callable[[int, int, str], None]] = None,
) -> ExportSummary:
    """导出到 out_dir；返回统计。progress(done, total, name)。"""
    summary = ExportSummary()
    total = len(items)
    diff_dir = os.path.join(out_dir, "diff")
    heat_dir = os.path.join(out_dir, "heat")
    side_dir = os.path.join(out_dir, "side")
    if options.export_annotated:
        os.makedirs(diff_dir, exist_ok=True)
    if options.export_heat:
        os.makedirs(heat_dir, exist_ok=True)
    if options.export_side:
        os.makedirs(side_dir, exist_ok=True)

    csv_rows: List[Dict[str, object]] = []
    used_stems: set = set()
    for idx, item in enumerate(items):
        label = item.name
        if progress is not None:
            progress(idx, total, label)

        # 优先用该配对自己的参数（per-image 忽略区域各不相同），
        # 未提供时才回退到整批共用的 params
        item_params = item.params if item.params is not None else params
        res = item.result
        try:
            # "仅导出有差异/异常的项"：差异项与尺寸不一致、缺文件等异常
            # 都要保留；只有「结果正常且确无差异」才跳过。
            if options.only_diff and item.status == "ok" and (
                res is None or (not res.has_diff and res.status == "ok")
            ):
                summary.skipped.append(label)
                csv_rows.append(_csv_row(item, item_params, "skipped"))
                continue

            stem = _safe_stem(item.stem or label)
            # 同批内去重，避免不同目录的同名图互相覆盖
            unique, n = stem, 2
            while unique.lower() in used_stems:
                unique = f"{stem}_{n}"
                n += 1
            stem = unique
            used_stems.add(stem.lower())
            if options.export_annotated:
                base = item.image_b if item.image_b is not None else item.image_a
                if res is not None:
                    aligned = res.ensure_aligned_b()
                    if aligned is not None:
                        base = aligned
                if base is not None:
                    # 无结果（缺文件等异常项）时至少导出原图，作为问题凭证
                    out_img = (render_annotated(base, res, item_params,
                                                draw_boxes=options.draw_boxes)
                               if res is not None else base.convert("RGB"))
                    path = os.path.join(diff_dir, f"{stem}_diff.png")
                    _atomic_save_image(out_img, path)
                    summary.exported.append(path)
            if options.export_heat and res is not None and res.mask is not None:
                path = os.path.join(heat_dir, f"{stem}_heat.png")
                _atomic_save_image(render_heat(res.mask, item_params.diff_color), path)
                summary.exported.append(path)
            if options.export_side and item.image_a is not None:
                b = item.image_b
                if res is not None:
                    aligned = res.ensure_aligned_b()
                    if aligned is not None:
                        b = aligned
                if b is not None:
                    path = os.path.join(side_dir, f"{stem}_side.png")
                    _atomic_save_image(render_side_by_side(item.image_a, b), path)
                    summary.exported.append(path)
            csv_rows.append(_csv_row(item, item_params, "ok"))
        except Exception as exc:  # 单张失败不中断整批
            summary.failed.append(f"{label}: {exc}")
            csv_rows.append(_csv_row(item, item_params, "failed"))

    if progress is not None:
        progress(total, total, "")

    if options.export_csv:
        csv_path = os.path.join(out_dir, "report.csv")
        csv_tmp = csv_path + ".tmp"
        try:
            # 与图片一致：先写临时文件再替换，避免中途失败留下半截 CSV
            with open(csv_tmp, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=[
                    "文件名", "状态", "尺寸A", "尺寸B", "对齐尺寸", "尺寸策略",
                    "对比算法", "容差", "差异像素", "差异占比(%)", "区域数",
                    "配准偏移", "边缘容错(px)", "排除噪声(px)", "导出结果", "备注",
                ])
                writer.writeheader()
                writer.writerows(csv_rows)
            os.replace(csv_tmp, csv_path)
            summary.exported.append(csv_path)
        except OSError as exc:
            # CSV 写失败不应让已导出的图片白费，记入失败清单继续返回
            try:
                if os.path.isfile(csv_tmp):
                    os.remove(csv_tmp)
            except OSError:
                pass
            summary.failed.append(f"report.csv: {exc}")

    return summary


def _csv_row(item: ExportItem, params: DiffParams, export_status: str) -> Dict[str, object]:
    res = item.result
    size_a = size_b = aligned = ""
    diff_px = ratio = regions = notes = ""
    shift = noise = edge = "—"
    algo = ALGO_MODE_LABELS.get(params.algo_mode, params.algo_mode)
    status = item.status
    if res is not None:
        size_a = f"{res.size_a[0]}x{res.size_a[1]}"
        size_b = f"{res.size_b[0]}x{res.size_b[1]}"
        # mismatch 未做像素对齐，避免把 A 尺寸误报为「对齐尺寸」
        aligned = f"{res.width}x{res.height}" if res.status == "ok" else "—"
        diff_px = res.diff_pixels if res.status == "ok" else "—"
        ratio = f"{res.ratio:.4f}" if res.status == "ok" else "—"
        regions = len(res.regions) if res.status == "ok" else "—"
        notes = "；".join(res.warnings + ([res.error] if res.error else []))
        if res.status == "ok":
            shift = f"({res.shift_dx:+d},{res.shift_dy:+d})"
            noise = res.noise_pixels
            edge = res.edge_pixels
        if res.status != "ok":
            status = res.status
    return {
        "文件名": item.name,
        "状态": status,
        "尺寸A": size_a,
        "尺寸B": size_b,
        "对齐尺寸": aligned,
        "尺寸策略": SIZE_STRATEGY_LABELS.get(params.size_strategy, params.size_strategy),
        "对比算法": algo,
        "容差": params.tolerance,
        "差异像素": diff_px,
        "差异占比(%)": ratio,
        "区域数": regions,
        "配准偏移": shift,
        "边缘容错(px)": edge,
        "排除噪声(px)": noise,
        "导出结果": export_status,
        "备注": notes,
    }