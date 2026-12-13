"""图片扫描、加载与文件名配对。"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

from PIL import Image, ImageOps

from ..constants import IMAGE_EXTS


@dataclass
class ImageItem:
    """单个图片文件。"""

    path: str

    @property
    def stem(self) -> str:
        return os.path.splitext(os.path.basename(self.path))[0]

    @property
    def key(self) -> str:
        return match_key(self.stem)

    @property
    def name(self) -> str:
        return os.path.basename(self.path)


def match_key(stem: str) -> str:
    """配对键：去首尾空格、大小写不敏感。"""
    return stem.strip().lower()


def scan_images(root: str) -> List[ImageItem]:
    """递归扫描目录下的图片文件，按相对路径排序保证稳定。

    以点开头的文件/目录视为隐藏或备份，不参与扫描。
    """
    items: List[ImageItem] = []
    if not os.path.isdir(root):
        return items
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            if fn.startswith("."):
                continue
            if os.path.splitext(fn)[1].lower() in IMAGE_EXTS:
                items.append(ImageItem(os.path.join(dirpath, fn)))
    items.sort(key=lambda it: (os.path.dirname(it.path).lower(), it.name.lower()))
    return items


def _open_rgb(path: str) -> Image.Image:
    """打开图片为 RGB，并确保底层文件句柄被关闭。

    空文件/损坏文件在这里就给出明确异常，避免下游拿到 0 尺寸图像后
    产生除零或空区域等连锁问题。

    两步归一化保证「所见即所比」：
    1. EXIF 方向：带 Orientation 标签的 JPEG（相机/手机导出）若按原始
       像素参与对比，A/B 方向不同会全图误报，先按标签转正；
    2. 透明通道：RGBA/P 图的 alpha<255 像素统一合成到白底——与 Qt
       界面显示、导出预览的背景一致，避免半透明区域被当成差异。
    """
    try:
        if os.path.getsize(path) < 32:
            raise ValueError(f"图片文件为空或过小：{os.path.basename(path)}")
    except OSError as exc:
        raise ValueError(f"无法访问图片：{os.path.basename(path)}（{exc}）") from exc
    with Image.open(path) as opened:
        opened.load()
        if opened.width <= 0 or opened.height <= 0:
            raise ValueError(f"图片尺寸无效：{os.path.basename(path)}")
        img = ImageOps.exif_transpose(opened)
        if img is None:  # 极老版本 Pillow 的行为差异
            img = opened
        if img.mode == "RGB":
            return img.copy()
        if img.mode in ("RGBA", "LA", "P"):
            rgba = img.convert("RGBA")
            canvas = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            canvas.alpha_composite(rgba)
            return canvas.convert("RGB")
        return img.convert("RGB")


def load_pair(path_a: str, path_b: str) -> Tuple[Image.Image, Image.Image]:
    """加载一对图片为 RGB。"""
    return _open_rgb(path_a), _open_rgb(path_b)


def load_rgb(path: str) -> Image.Image:
    return _open_rgb(path)


@dataclass
class ImagePair:
    """一组待比对的图片。"""

    a: Optional[ImageItem]
    b: Optional[ImageItem]
    key: str
    # 配对组内序号（同 stem 多文件时区分）
    index: int = 0

    @property
    def display_name(self) -> str:
        base = self.a.name if self.a else (self.b.name if self.b else "?")
        if self.a and self.b and self.a.name != self.b.name:
            return f"{self.a.name}  ⇄  {self.b.name}"
        if self.index > 0:
            return f"{base}  #{self.index + 1}"
        return base

    @property
    def status(self) -> str:
        if self.a is None:
            return "unmatched_b"
        if self.b is None:
            return "unmatched_a"
        return "mismatched"

    @property
    def is_comparable(self) -> bool:
        return self.a is not None and self.b is not None

    def exists(self) -> bool:
        return bool(
            (self.a and os.path.isfile(self.a.path))
            or (self.b and os.path.isfile(self.b.path))
        )

    def ignore_key(self) -> str:
        """单图忽略区域的存储键。"""
        if self.a:
            return self.a.key
        if self.b:
            return self.b.key
        return self.key

    @property
    def export_stem(self) -> str:
        """导出文件主干：优先 A 文件名，同 key 多文件时附加序号区分。"""
        base = ""
        if self.a is not None:
            base = self.a.stem
        elif self.b is not None:
            base = self.b.stem
        if not base:
            base = self.key or "image"
        if self.index > 0:
            base = f"{base}_{self.index + 1}"
        return base


def build_pairs(items_a: Iterable[ImageItem], items_b: Iterable[ImageItem]) -> List[ImagePair]:
    """按文件名主名配对两组图片。

    规则：
    - 键 = stem 去空格小写；扩展名不同也可配对
    - 同键多文件按扫描顺序下标配对，多出的单独列出
    - 结果排序：已配对（按名）在前，未匹配在后
    """
    map_a: Dict[str, List[ImageItem]] = {}
    map_b: Dict[str, List[ImageItem]] = {}
    for it in items_a:
        map_a.setdefault(it.key, []).append(it)
    for it in items_b:
        map_b.setdefault(it.key, []).append(it)

    pairs: List[ImagePair] = []
    for key in sorted(set(map_a) | set(map_b)):
        la = map_a.get(key, [])
        lb = map_b.get(key, [])
        for i in range(max(len(la), len(lb))):
            a = la[i] if i < len(la) else None
            b = lb[i] if i < len(lb) else None
            pairs.append(ImagePair(a=a, b=b, key=key, index=i))

    pairs.sort(key=lambda p: (not p.is_comparable, p.display_name.lower()))
    return pairs


def find_unmatched_a(pairs: Iterable[ImagePair]) -> List[ImageItem]:
    """返回尚未匹配 B 图的 A 组图片（常用于 ADB 截图待命名列表）。"""
    return [p.a for p in pairs if p.a is not None and p.b is None]


def copy_into_dir(src_paths: Iterable[str], dest_dir: str) -> List[str]:
    """把图片文件复制进目标组目录，返回落盘后的新路径列表。

    同名文件已存在时追加序号（name_1.png），不覆盖原有文件。
    """
    os.makedirs(dest_dir, exist_ok=True)
    saved: List[str] = []
    for src in src_paths:
        if not os.path.isfile(src):
            continue
        ext = os.path.splitext(src)[1]
        if ext.lower() not in IMAGE_EXTS:
            continue
        stem = os.path.splitext(os.path.basename(src))[0]
        dest = os.path.join(dest_dir, f"{stem}{ext}")
        n = 1
        while os.path.exists(dest):
            dest = os.path.join(dest_dir, f"{stem}_{n}{ext}")
            n += 1
        shutil.copy2(src, dest)
        saved.append(dest)
    return saved


def unique_target_path(dest_dir: str, stem: str, ext: str = ".png") -> str:
    """在目标目录中为 stem 生成不冲突的文件路径（不创建文件）。"""
    dest = os.path.join(dest_dir, f"{stem}{ext}")
    n = 1
    while os.path.exists(dest):
        dest = os.path.join(dest_dir, f"{stem}_{n}{ext}")
        n += 1
    return dest