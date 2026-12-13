"""纯常量（不依赖 Qt），供 core 与 ui 共用。"""
from __future__ import annotations

from typing import Tuple

APP_NAME = "多截图批量对比工具"
APP_VERSION = "1.0.0"
PROJECT_EXT = "mcmp"

# 关于 / 开源信息
GITHUB_OWNER_REPO = "YUAN207520/screenshot-compare"
GITHUB_REPO_URL = f"https://github.com/{GITHUB_OWNER_REPO}"
GITHUB_RELEASES_URL = f"{GITHUB_REPO_URL}/releases"
GITHUB_LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_OWNER_REPO}/releases/latest"
LICENSE_NAME = "MIT"
APP_DESCRIPTION = (
    "车机 HMI 截图与 UI 设计稿的批量视觉比对工具。"
    "文件名自动配对，支持并排 / 叠加 / 差异 / 闪烁四种查看模式，"
    "像素级差异高亮与区域标记，批量导出标注图与 CSV 报告，"
    "并支持 ADB 直连截图。"
)

# 尺寸策略
SIZE_SCALE = "scale"
SIZE_OVERLAP = "overlap"
SIZE_MISMATCH = "mismatch"

SIZE_STRATEGY_LABELS = {
    SIZE_SCALE: "缩放到 A 尺寸后对比",
    SIZE_OVERLAP: "仅比较重叠区域",
    SIZE_MISMATCH: "尺寸不一致直接标记",
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}

# 对比算法模式
MODE_CLASSIC = "classic"   # 逐通道差值 + 容差（原有行为，最快）
MODE_SMART = "smart"       # 感知色差 + 结构相似度 + 自动配准 + 噪声抑制

ALGO_MODE_LABELS = {
    MODE_CLASSIC: "经典（原始像素差）",
    MODE_SMART: "智能（默认：感知色差+结构相似度）",
}

# 默认容差：注册表/项目文件里超出合理范围的值一律回落到此值
DEFAULT_TOLERANCE = 5
TOLERANCE_MAX = 64

# 智能模式参数默认值
DEFAULT_DELTA_E = 2.3      # CIEDE2000 JND（刚可分辨），低于此视为无差异
DEFAULT_SSIM_FLOOR = 0.90  # 局部 SSIM 低于此才认定为结构变化
DEFAULT_MAX_SHIFT = 2      # 自动配准最大位移（像素）


def clamp_tolerance(raw: object) -> int:
    """把任意来源的容差输入规整为合法值，脏数据回落到默认值。"""
    try:
        value = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_TOLERANCE
    if 0 <= value <= TOLERANCE_MAX:
        return value
    return DEFAULT_TOLERANCE

Rect = Tuple[float, float, float, float]  # 归一化 x, y, w, h（0..1，相对 A 图）