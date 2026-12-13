"""配置、QSettings 包装与项目文件序列化。"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QSettings

from .constants import (
    APP_NAME,
    APP_VERSION,
    DEFAULT_TOLERANCE,
    IMAGE_EXTS,
    PROJECT_EXT,
    SIZE_MISMATCH,
    SIZE_OVERLAP,
    SIZE_SCALE,
    SIZE_STRATEGY_LABELS,
    Rect,
    clamp_tolerance,
)
from .ui.style import GLOBAL_QSS

__all__ = [
    "APP_NAME",
    "APP_VERSION",
    "PROJECT_EXT",
    "SIZE_SCALE",
    "SIZE_OVERLAP",
    "SIZE_MISMATCH",
    "SIZE_STRATEGY_LABELS",
    "IMAGE_EXTS",
    "Rect",
    "apply_app_style",
    "Settings",
    "app_base_dir",
    "find_adb",
    "find_bundled_adb",
    "bundled_adb_dir",
    "ProjectData",
    "load_project",
]


def apply_app_style(app) -> None:
    app.setStyleSheet(GLOBAL_QSS)


class Settings:
    """QSettings 便捷包装（注册表持久化）。"""

    KEY_ADB = "adb/path"
    KEY_LAST_PROJECT = "project/last"
    KEY_TOLERANCE = "diff/tolerance"
    KEY_SIZE_STRATEGY = "diff/size_strategy"
    KEY_LAST_A_DIR = "dirs/last_a"
    KEY_LAST_B_DIR = "dirs/last_b"
    KEY_EXPORT_DIR = "export/last_dir"
    KEY_DIFF_COLOR = "diff/color"
    KEY_THUMB_SIZE = "ui/thumb"
    KEY_ALGO_MODE = "diff/algo_mode"
    KEY_DELTA_E = "diff/delta_e"
    KEY_SSIM_FLOOR = "diff/ssim_floor"
    KEY_AUTO_REGISTER = "diff/auto_register"
    KEY_IGNORE_NOISE = "diff/ignore_noise"
    KEY_EDGE_TOLERANCE = "diff/edge_tolerance"
    KEY_SMART_MIGRATED = "diff/smart_migrated"

    def __init__(self) -> None:
        self._s = QSettings(
            os.environ.get("SC_SETTINGS_ORG", "ScreenshotCompare"),
            os.environ.get("SC_SETTINGS_APP", "MultiCompare"),
        )
        self._adb_cache: Optional[str] = None

    def value(self, key: str, default: Any = None) -> Any:
        """读取设置，并按 default 的类型做一次规范化。

        QSettings 在 Windows 上会把 bool/int/float 存成字符串（如 "false"、
        "3"）。若原样返回，`if value:` 会把 "false" 判成真，导致用户
        关闭过的开关永远关不掉。这里以 default 的类型为准还原。
        """
        raw = self._s.value(key, default)
        if raw is default or default is None:
            return raw
        if isinstance(default, bool):
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, str):
                return raw.strip().lower() in ("1", "true", "yes", "on")
            return bool(raw)
        if isinstance(default, int):
            # bool 是 int 的子类，但 QSettings 不会把 int 存成 bool；
            # 若真读回 bool，也按 0/1 还原为 int，保持类型契约。
            try:
                return int(raw)
            except (TypeError, ValueError):
                return default
        if isinstance(default, float):
            try:
                return float(raw)
            except (TypeError, ValueError):
                return default
        if isinstance(default, str):
            return str(raw)
        return raw

    def dir_value(self, key: str, default: str = "") -> str:
        """读取目录类设置：路径已不存在时返回默认值。

        临时目录/移动硬盘里的旧记录残留下来会让默认路径指向不存在的
        位置，这里统一兜底。
        """
        raw = str(self.value(key, "") or "")
        if raw and os.path.isdir(raw):
            return raw
        return default

    def set(self, key: str, value: Any) -> None:
        self._s.setValue(key, value)

    @property
    def adb_path(self) -> str:
        path = str(self.value(self.KEY_ADB, "") or "")
        if path and os.path.isfile(path):
            return path
        # find_adb 会逐一探测多个盘符/目录；本属性被 UI 频繁读取，
        # 探测结果进程内缓存一次即可（用户手动改路径会走 setter 重新探测）。
        if self._adb_cache is None:
            self._adb_cache = find_adb()
        return self._adb_cache

    @adb_path.setter
    def adb_path(self, path: str) -> None:
        self._adb_cache = None
        self.set(self.KEY_ADB, path)


def _app_base_dir() -> str:
    """程序根目录：打包后为 exe 所在目录，源码运行为项目根。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    # config.py 位于 <项目根>/screenshot_compare/config.py，上溯两级
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def app_base_dir() -> str:
    """对外公开的程序根目录（便携式布局基准）。

    A/B 组目录、ADB 截图目录等默认值都以此为基准，
    使软件可以放在任意位置（含 U 盘）直接使用。
    """
    return _app_base_dir()


def bundled_adb_dir() -> str:
    """软件自带 adb 的根目录（打包后为 exe 同级，源码运行为项目根）。

    约定布局：
        <base>/bundled_adb/platform-tools/adb.exe
        <base>/bundled_adb/adb.exe
    """
    return os.path.join(_app_base_dir(), "bundled_adb")


def find_bundled_adb() -> str:
    """查找软件自带的 adb.exe，找不到返回空串。"""
    root = bundled_adb_dir()
    for rel in ("platform-tools/adb.exe", "platform-tools/adb", "adb.exe", "adb"):
        path = os.path.join(root, *rel.split("/"))
        if os.path.isfile(path):
            return path
    return ""


def find_adb() -> str:
    """按优先级探测 adb.exe（兼容源码运行与 PyInstaller 打包）。

    顺序：程序目录及其上溯若干级 → Android SDK 标准位置 → PATH
          → 软件自带（bundled_adb/）作为最终兜底。
    都找不到时返回 "adb"，交由子进程在 PATH 中解析（失败会给出明确提示）。
    """
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    candidates: List[str] = []
    # 1) 程序目录及最多 4 级上溯，覆盖 "把 exe 放在别处、platform-tools 在上级" 的常见布局
    cur = base
    for _ in range(5):
        candidates.append(os.path.join(cur, "platform-tools", "adb.exe"))
        candidates.append(os.path.join(cur, "adb.exe"))
        candidates.append(os.path.join(cur, "_internal", "platform-tools", "adb.exe"))
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent

    # 2) Android SDK 与环境变量的标准位置
    for env in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        root = os.environ.get(env, "")
        if root:
            candidates.append(os.path.join(root, "platform-tools", "adb.exe"))
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates.append(os.path.join(local_app, "Android", "Sdk", "platform-tools", "adb.exe"))
    for drive in ("C:", "D:", "E:"):
        candidates.append(os.path.join(drive + os.sep, "Android", "platform-tools", "adb.exe"))
        candidates.append(os.path.join(drive + os.sep, "platform-tools", "adb.exe"))
        candidates.append(os.path.join(drive + os.sep, "adb", "adb.exe"))

    for c in candidates:
        if os.path.isfile(c):
            return c

    # 3) 系统 PATH
    from shutil import which
    found = which("adb")
    if found:
        return found

    # 4) 兜底：软件自带的 adb
    bundled = find_bundled_adb()
    return bundled or "adb"


@dataclass
class ProjectData:
    """项目文件内容（*.mcmp，JSON）。"""

    a_dir: str = ""
    b_dir: str = ""
    tolerance: int = DEFAULT_TOLERANCE
    size_strategy: str = SIZE_SCALE
    global_ignore: List[Rect] = field(default_factory=list)
    # 文件名 stem（小写） -> 矩形列表
    per_image_ignore: Dict[str, List[Rect]] = field(default_factory=dict)
    export_only_diff: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": APP_VERSION,
            "a_dir": self.a_dir,
            "b_dir": self.b_dir,
            "tolerance": self.tolerance,
            "size_strategy": self.size_strategy,
            "global_ignore": [list(r) for r in self.global_ignore],
            "per_image_ignore": {k: [list(r) for r in v] for k, v in self.per_image_ignore.items()},
            "export_only_diff": self.export_only_diff,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProjectData":
        def _rects(value: Any) -> List[Rect]:
            """容错解析矩形列表：非列表值、非法项一律跳过。

            旧版本或手工编辑过的项目文件可能把 rect 写成字符串，
            直接 tuple(r) 会把字符串拆成字符元组，产生非法矩形。
            """
            if not isinstance(value, (list, tuple)):
                return []
            out: List[Rect] = []
            for r in value:
                if not isinstance(r, (list, tuple)) or len(r) != 4:
                    continue
                try:
                    out.append((float(r[0]), float(r[1]), float(r[2]), float(r[3])))
                except (TypeError, ValueError):
                    continue
            return out

        raw_per = data.get("per_image_ignore", {})
        if not isinstance(raw_per, dict):
            raw_per = {}
        return cls(
            a_dir=str(data.get("a_dir", "")),
            b_dir=str(data.get("b_dir", "")),
            tolerance=clamp_tolerance(data.get("tolerance", DEFAULT_TOLERANCE)),
            size_strategy=str(data.get("size_strategy", SIZE_SCALE)),
            global_ignore=_rects(data.get("global_ignore", [])),
            per_image_ignore={
                str(k): _rects(v) for k, v in raw_per.items()
            },
            export_only_diff=bool(data.get("export_only_diff", True)),
        )

    def save(self, path: str) -> None:
        """原子写入：先写临时文件再替换，避免中断导致项目文件损坏。"""
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass  # 某些文件系统不支持 fsync，忽略即可
            os.replace(tmp, path)
        except Exception:
            # 失败时清掉临时文件，避免在项目目录留下垃圾
            try:
                if os.path.isfile(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise

    @classmethod
    def load(cls, path: str) -> "ProjectData":
        with open(path, "r", encoding="utf-8") as f:
            return cls.from_dict(json.load(f))


def load_project(path: str) -> Optional[ProjectData]:
    try:
        return ProjectData.load(path)
    except (OSError, ValueError):
        return None