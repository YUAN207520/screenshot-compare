"""生成应用图标。

图形语义：深色圆角底 + 两张错位叠放的截图卡片 + 红色差异标记。
纯用 Qt 绘制（无外部素材），可随时重跑以调整配色/尺寸。

用法：
    python tools/make_icon.py
输出：
    assets/icon.ico        （16/24/32/48/64/128/256 多尺寸，用于 exe 与窗口）
    assets/icon_256.png    （闪屏/关于对话框用）
"""
from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import QApplication

# 与 style.py 保持一致的主色
ACCENT = QColor("#2f81f7")
DIFF = QColor("#e5484d")
BG_DEEP = QColor("#141920")
CARD_FRONT = QColor("#dfe6ef")
LINE_DARK = QColor("#5b6674")
LINE_MID = QColor("#98a5b6")

ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)


def _round_rect(path: QPainterPath, rect: QRectF, radius: float) -> None:
    path.addRoundedRect(rect, radius, radius)


def draw_icon(size: int) -> QImage:
    """按目标尺寸绘制图标。坐标以 256 为设计基准，按 size/256 缩放。

    小尺寸（<=32）刻意简化：去掉后方卡片与细节线条，避免糊成一团。
    """
    scale = size / 256.0
    img = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
    p.scale(scale, scale)

    tiny = size <= 32

    # ---- 底：深色圆角方块，轻微垂直渐变增加体积感
    plate = QRectF(8, 8, 240, 240)
    grad = QLinearGradient(plate.topLeft(), plate.bottomLeft())
    grad.setColorAt(0.0, QColor("#20262f"))
    grad.setColorAt(1.0, BG_DEEP)
    plate_path = QPainterPath()
    _round_rect(plate_path, plate, 52)
    p.fillPath(plate_path, QBrush(grad))
    p.setPen(QPen(QColor(255, 255, 255, 26), 2))
    p.drawPath(plate_path)

    p.setPen(Qt.NoPen)

    # ---- 后方卡片（B 组：车机截图），偏右上，颜色偏深
    if not tiny:
        back = QRectF(88, 56, 122, 96)
        back_path = QPainterPath()
        _round_rect(back_path, back, 10)
        p.fillPath(back_path, QBrush(QColor("#3d4756")))
        p.setPen(QPen(QColor(255, 255, 255, 26), 2))
        p.drawPath(back_path)
        p.setPen(Qt.NoPen)

    # ---- 前方卡片（A 组：设计稿），偏左下
    if tiny:
        front = QRectF(46, 52, 168, 152)
        radius = 18
    else:
        front = QRectF(46, 92, 152, 112)
        radius = 12
    front_path = QPainterPath()
    _round_rect(front_path, front, radius)
    p.fillPath(front_path, QBrush(CARD_FRONT))

    # ---- 卡片内容：标题条 + 两行正文（小尺寸省略）
    if not tiny:
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(ACCENT))
        title_bar = QPainterPath()
        _round_rect(title_bar, QRectF(66, 108, 54, 10), 5)
        p.fillPath(title_bar, QBrush(ACCENT))

        p.setBrush(QBrush(LINE_DARK))
        for y, w in ((128, 86), (144, 70), (160, 78)):
            row = QPainterPath()
            _round_rect(row, QRectF(66, y, w, 8), 4)
            p.fillPath(row, QBrush(LINE_MID if y == 128 else LINE_DARK))

    # ---- 差异高亮：卡片右下区域的红色错位标记（核心语义）
    # 红色方框 + 内部错位色块，表示「同一位置两次内容不一致」。
    # 必须完全落在前方卡片内，否则视觉上像图层错乱。
    if tiny:
        dbox = QRectF(74, 96, 116, 92)
        off = QRectF(94, 114, 76, 56)
        pen_w = 16
    else:
        dbox = QRectF(122, 132, 62, 50)
        off = QRectF(132, 142, 40, 28)
        pen_w = 4
    p.setPen(QPen(DIFF, pen_w, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(Qt.NoBrush)
    p.drawRect(dbox)

    # 错位残影：左上方的浅色块 + 右下方半透明红块，制造「未对齐」观感
    p.setPen(Qt.NoPen)
    p.setBrush(QBrush(QColor(229, 72, 77, 200)))
    p.drawRect(off.translated(5, 4))
    p.setBrush(QBrush(QColor(255, 255, 255, 96)))
    p.drawRect(off)

    # ---- 强调角标：右上角一个小蓝点，呼应主色
    if not tiny:
        p.setBrush(QBrush(ACCENT))
        p.drawEllipse(QPointF(214, 62), 9, 9)

    p.end()
    return img


def _qimage_to_pil(qimg: QImage) -> "object":
    """QImage → PIL Image（RGBA）。走内存缓冲，不落盘临时文件。"""
    from PIL import Image

    qimg = qimg.convertToFormat(QImage.Format_RGBA8888)
    w, h = qimg.width(), qimg.height()
    buf = qimg.constBits()
    return Image.frombuffer("RGBA", (w, h), bytes(buf), "raw", "RGBA", 0, 1)


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    _ = app  # 仅需 QGuiApplication 存在即可绘制

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out_dir = os.path.join(root, "assets")
    os.makedirs(out_dir, exist_ok=True)

    frames = [_qimage_to_pil(draw_icon(s)) for s in ICO_SIZES]

    ico_path = os.path.join(out_dir, "icon.ico")
    frames[-1].save(ico_path, format="ICO", sizes=[(s, s) for s in ICO_SIZES])

    png_path = os.path.join(out_dir, "icon_256.png")
    frames[-1].save(png_path, format="PNG")

    print("已生成：", ico_path, os.path.getsize(ico_path), "bytes")
    print("已生成：", png_path, os.path.getsize(png_path), "bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())