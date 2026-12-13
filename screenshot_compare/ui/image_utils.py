"""PIL 图像 ↔ Qt 图像转换与坐标换算辅助。"""
from __future__ import annotations

from PIL import Image
from PySide6.QtCore import QRectF
from PySide6.QtGui import QImage, QPixmap

from ..constants import Rect


def pil_to_qimage(img: Image.Image) -> QImage:
    """PIL(RGB/RGBA) → QImage（深拷贝，脱离 PIL 缓冲）。"""
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA")
    data = img.tobytes("raw", img.mode)
    fmt = QImage.Format_RGBA8888 if img.mode == "RGBA" else QImage.Format_RGB888
    qimg = QImage(data, img.width, img.height, img.width * len(img.mode), fmt)
    return qimg.copy()


def pil_to_qpixmap(img: Image.Image) -> QPixmap:
    return QPixmap.fromImage(pil_to_qimage(img))


def qimage_to_pil(qimg: QImage) -> Image.Image:
    """QImage → PIL(RGB/RGBA)。深拷贝，避免引用 Qt 内部缓冲。"""
    if qimg.isNull():
        return Image.new("RGB", (1, 1), (0, 0, 0))
    fmt = QImage.Format_RGBA8888
    if qimg.format() != fmt:
        qimg = qimg.convertToFormat(fmt)
    qimg = qimg.copy()
    buf = qimg.constBits()
    # PySide6 的 constBits 可能返回 memoryview，转 bytes 更安全
    data = bytes(buf)
    return Image.frombuffer("RGBA", (qimg.width(), qimg.height()), data,
                            "raw", "RGBA", 0, 1).convert("RGB")


def normalized_to_scene(rect: Rect, width: int, height: int) -> QRectF:
    x, y, w, h = rect
    return QRectF(x * width, y * height, w * width, h * height)


def scene_to_normalized(rect: QRectF, width: int, height: int) -> Rect:
    if width <= 0 or height <= 0:
        return (0.0, 0.0, 0.0, 0.0)
    x = max(0.0, min(1.0, rect.x() / width))
    y = max(0.0, min(1.0, rect.y() / height))
    w = max(0.0, min(1.0 - x, rect.width() / width))
    h = max(0.0, min(1.0 - y, rect.height() / height))
    return (x, y, w, h)