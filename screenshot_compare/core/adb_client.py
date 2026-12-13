"""ADB 设备管理、无线连接与截图。"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from typing import List, Optional

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_IEND = b"\x00\x00\x00\x00IEND\xaeB`\x82"
PNG_IEND_SEARCH_WINDOW = 64


def is_valid_png(data: bytes, verify_decode: bool = False) -> bool:
    """校验 PNG 是否可正常使用。

    verify_decode=True 时用 Pillow 完整解码，可发现数据块损坏（如并发写入导致的
    中间内容错乱）；代价是几十毫秒，适合后台线程调用。
    """
    if not data or len(data) < 64 or not data.startswith(PNG_SIGNATURE):
        return False
    # IEND 是 PNG 的最后一个数据块；尾部可能被追加 NUL 填充，故在尾部窗口内查找
    if PNG_IEND not in data[-PNG_IEND_SEARCH_WINDOW:]:
        return False
    if verify_decode:
        import io
        try:
            from PIL import Image
            with Image.open(io.BytesIO(data)) as im:
                im.load()
        except Exception:
            return False
    return True


class AdbError(RuntimeError):
    """ADB 操作失败（消息为可直接展示的中文）。"""


@dataclass
class AdbDevice:
    serial: str
    state: str
    model: str = ""

    @property
    def online(self) -> bool:
        return self.state == "device"

    @property
    def label(self) -> str:
        if self.model:
            return f"{self.serial} ({self.model})"
        return self.serial


def _decode(data: bytes) -> str:
    """adb 输出可能是 UTF-8/GBK；两者都失败时用替换字符兜底。

    不要再加 latin-1：它能解码任意字节序列，会让后面的兜底永不生效，
    还会把真正的编码问题掩盖成乱码。
    """
    for enc in ("utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


class AdbClient:
    """基于子进程的 adb 封装。所有方法同步执行，调用方负责放入线程。"""

    def __init__(self, adb_path: str = "adb", timeout: float = 30.0) -> None:
        self.adb_path = adb_path or "adb"
        self.timeout = timeout

    # ------------------------------------------------------------ 基础

    def available(self) -> bool:
        if os.path.isfile(self.adb_path):
            return True
        from shutil import which
        return bool(which(self.adb_path))

    def _run(self, args: List[str], timeout: Optional[float] = None) -> bytes:
        cmd = [self.adb_path] + args
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout or self.timeout,
                creationflags=creationflags,
            )
        except FileNotFoundError:
            raise AdbError(
                f"未找到 adb 可执行文件：{self.adb_path}\n"
                "已尝试系统 PATH、常见 SDK 目录与软件自带 adb。\n"
                "请将 adb.exe 放入程序的 bundled_adb/platform-tools/ 目录，"
                "或在「设置 → ADB 路径」中指定 adb.exe。")
        except subprocess.TimeoutExpired:
            raise AdbError(f"ADB 命令超时（{' '.join(cmd)}）")
        except OSError as exc:
            raise AdbError(f"无法执行 ADB：{exc}")

        if proc.returncode != 0:
            err = _decode(proc.stderr).strip() or _decode(proc.stdout).strip()
            raise AdbError(f"ADB 命令失败：{err or '未知错误'}")
        return proc.stdout

    # ------------------------------------------------------------ 设备

    def devices(self) -> List[AdbDevice]:
        out = _decode(self._run(["devices", "-l"]))
        devices: List[AdbDevice] = []
        for line in out.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            model = ""
            for part in parts[2:]:
                if part.startswith("model:"):
                    model = part.split(":", 1)[1].replace("_", " ")
                    break
            devices.append(AdbDevice(serial=serial, state=state, model=model))
        return devices

    def connect(self, address: str) -> str:
        address = address.strip()
        if not address:
            raise AdbError("请输入 IP:端口，例如 192.168.1.20:5555")
        if ":" not in address:
            address = f"{address}:5555"
        out = _decode(self._run(["connect", address], timeout=15)).strip()
        if "connected" not in out.lower():
            raise AdbError(out or f"连接 {address} 失败")
        return out

    def disconnect(self, address: str) -> str:
        address = address.strip()
        out = _decode(self._run(["disconnect", address], timeout=10)).strip()
        return out or "已断开"

    def resolution(self, serial: str) -> str:
        try:
            out = _decode(self._run(["-s", serial, "shell", "wm", "size"], timeout=10))
        except AdbError:
            return "未知分辨率"
        match = re.search(r"(\d+x\d+)", out)
        return match.group(1) if match else "未知分辨率"

    # ------------------------------------------------------------ 截图

    def screencap(self, serial: str) -> bytes:
        """截取设备屏幕，返回 PNG 字节。优先 exec-out，失败兜底 pull。"""
        if not serial:
            raise AdbError("未选择设备")
        primary_error = ""
        try:
            data = self._run(["-s", serial, "exec-out", "screencap", "-p"], timeout=30)
            if is_valid_png(data, verify_decode=True):
                return data
            primary_error = (
                f"exec-out 返回的数据不完整（{len(data)} 字节，缺少 IEND 块）"
                if data.startswith(PNG_SIGNATURE) else "exec-out 返回的数据不是 PNG")
        except AdbError as exc:
            primary_error = str(exc)
        try:
            return self._screencap_via_pull(serial)
        except AdbError as exc:
            raise AdbError(f"{exc}\n（exec-out 方式也失败：{primary_error}）")

    def _screencap_via_pull(self, serial: str) -> bytes:
        # 每次使用唯一的远端文件名，避免连续截图时并发调用互相覆盖/删除
        token = f"{os.getpid()}_{uuid.uuid4().hex[:10]}"
        remote = f"/sdcard/mcmp_screencap_{token}.png"
        local_tmp = os.path.join(
            tempfile.gettempdir(), f"mcmp_screencap_{token}.png")
        try:
            self._run(["-s", serial, "shell", "screencap", "-p", remote], timeout=30)
            self._run(["-s", serial, "pull", remote, local_tmp], timeout=60)
            with open(local_tmp, "rb") as f:
                data = f.read()
            if not is_valid_png(data, verify_decode=True):
                raise AdbError("截图数据不完整（设备返回的 PNG 损坏或被截断）")
            return data
        except AdbError as exc:
            raise AdbError(f"截图失败：{exc}")
        finally:
            try:
                self._run(["-s", serial, "shell", "rm", "-f", remote], timeout=10)
            except AdbError:
                pass
            if os.path.isfile(local_tmp):
                try:
                    os.remove(local_tmp)
                except OSError:
                    pass