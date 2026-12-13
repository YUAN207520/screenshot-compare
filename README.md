# 多截图批量对比工具

车机 HMI 截图与 UI 设计稿的批量视觉比对工具（Windows / Python / PySide6）。

> 仓库地址：https://github.com/YUAN207520/screenshot-compare

**绿色免安装**：下载发布包解压后直接双击 `多截图批量对比工具.exe` 运行，
无需安装、不写系统目录；配置仅保存在当前用户注册表中。

## 功能

- **两组导入 · 文件名自动配对**：A 组（设计稿基准）与 B 组（车机实际截图）分别导入，按文件名主名自动配对；大小写、空格、扩展名差异均可匹配，多余的自动列为未匹配。
- **拖放与粘贴导入**
  - 并排模式下把图片拖到左侧视图即放入 A 组、右侧视图即放入 B 组；拖动时视图高亮并提示目标组
  - 拖入文件夹 = 直接把该文件夹设为该组目录
  - 同名文件不覆盖，自动追加序号（`home.png` → `home_1.png`）
  - `Ctrl+V` 粘贴剪贴板图片；目标组按当前配对缺失侧自动判断，文件名优先沿用配对中另一侧的文件名
- **四种查看模式**
  - 并排：A/B 双视图，缩放与平移双向联动，两侧同比例
  - 叠加：B 以可调透明度（0–100%）叠加在 A 上
  - 差异：像素级差异半透明高亮 + 区域边框与序号 + 左上角统计条
  - 闪烁：A/B 定时交替显示，快速肉眼定位差异
- **像素差异对比**：逐通道差值阈值（容差 0–255，默认 10），统计差异像素数与占比
- **自动标记差异区域**：16px 网格连通域聚类 + 像素级 bbox 收紧，过滤噪声小区域，最多标记 500 个区域
- **尺寸不一致处理**（可在设置中切换）：缩放到 A 尺寸后对比（默认，宽高比差异 >5% 时警告）／仅比较重叠区域／直接标记不一致
- **忽略遮罩区域**：右键拖拽框选，可选「全局忽略（所有图生效）」或「仅此图忽略」；坐标归一化存储，随项目保存
- **批量导出**：差异标注图、差异高亮图（黑底）、并排图、CSV 报告；可按「仅导出有差异项」过滤；导出在后台线程进行
- **ADB 直连截图**（USB + 无线）
  - 自动探测 adb（程序目录 / 打包目录 / `platform-tools` / PATH / 设置中手动指定）
  - 设备列表、`IP:端口` 无线连接/断开、分辨率显示
  - `exec-out screencap` 截图，自动兜底 `screencap + pull`
  - **按设计稿文件名命名**：自动预选左侧列表中当前选中的配对名，下拉切换其他待截图文件，也可直接编辑文件名
  - 连续截图：按间隔自动编号保存，便于翻页抓图
- **项目管理**：`*.mcmp`（JSON）保存目录、容差、策略、忽略区域、导出偏好；启动时自动恢复上次会话
- **关于与更新检查**：帮助 → 关于，显示版本号、功能简介、MIT 开源说明，提供 GitHub 仓库/发布页跳转；
  「检查更新」在线读取 GitHub 最新 Release 并与当前版本比较

## 直接使用（免安装）

从 [Releases](https://github.com/YUAN207520/screenshot-compare/releases/latest) 下载
`MultiScreenshotCompare-v1.0.0-win64.zip`，解压到任意目录，
双击 `多截图批量对比工具.exe` 即可运行——无需安装。

> 校验完整性：同页面下载 `SHA256SUMS.txt`，用 `certutil -hashfile <zip> SHA256` 比对。

如需 ADB 截图，把 `platform-tools` 文件夹放到 exe 同目录即可自动识别；
`platform-tools` 需自行从 [Android SDK 官网](https://developer.android.com/tools/releases/platform-tools) 下载。

配置（adb 路径、容差、上次会话等）保存在当前用户注册表
`HKCU\Software\ScreenshotCompare`，不写入程序目录，可整体移动或删除程序文件夹。

## 从源码运行

```bat
start.bat
```

或手动：

```bat
python main.py
```

### 依赖

```
numpy>=1.20        # 差计算加速；缺失时自动降级为纯 Pillow 实现
Pillow>=9.0
PySide6>=6.5,<6.6
```

依赖安装：`python -m pip install -r requirements.txt`

## 打包为 exe

```bat
build.bat
```

产物：`dist\多截图批量对比工具\多截图批量对比工具.exe`（单目录绿色版，约 140 MB）
整个 `dist\多截图批量对比工具` 文件夹可直接拷贝分发，双击 exe 即用。
如需使用 ADB，把 `platform-tools` 文件夹（含 `adb.exe`）放到 exe 同目录即可自动识别。
`platform-tools` 需自行从 [Android SDK 官网](https://developer.android.com/tools/releases/platform-tools) 下载（本仓库不包含）。

## 使用流程（典型）

1. **导入 A 组**：选择设计稿目录
2. **ADB 截图**：连接车机 → 选择待截图文件名 → 立即截图（或开始连续截图）
3. **开始对比**：自动逐对计算，列表按状态着色，可切「仅差异」筛选排序
4. **定位差异**：切换「差异」模式看红框与序号；或「闪烁」模式快速确认
5. **屏蔽动态区**：开启「框选忽略区域」，右键框选时间/车速等区域 → 加入全局忽略
6. **导出**：仅导出差异项，得到 `diff/`（标注图）、`heat/`（高亮图）、`side/`（并排图）与 `report.csv`

## 快捷键

| 按键 | 功能 |
|---|---|
| ← / → | 切换配对 |
| F | 适应窗口 |
| 1 | 原始尺寸 100% |
| 双击左键 | 适应窗口 |
| 滚轮 | 以鼠标为中心缩放 |
| 左键 / 中键拖动 | 平移（并排模式下 A/B 联动） |
| 右键拖动 | 框选忽略区域（需开启「框选忽略区域」） |
| Ctrl+R | 重新对比全部 |
| Ctrl+D | 重新对比当前 |
| Ctrl+E | 批量导出 |
| Ctrl+V | 粘贴剪贴板图片 |
| F5 | 重新扫描目录 |

## 目录结构

```
main.py                     入口
start.bat / build.bat       启动 / 打包脚本
app.spec                    PyInstaller 配置
screenshot_compare/
├── constants.py            纯常量（尺寸策略、扩展名等）
├── config.py               QSettings、project(*.mcmp) 序列化、adb 探测
├── core/
│   ├── image_loader.py     目录扫描、文件名配对、图像加载
│   ├── diff_engine.py      差异掩膜、区域聚类、标注图/高亮图/并排图渲染
│   ├── adb_client.py       adb 设备/连接/截图（带 pull 兜底）
│   └── exporter.py         批量导出 + CSV 报告
└── ui/
    ├── main_window.py      主窗口、菜单、工具栏、后台调度
    ├── compare_workspace.py 四模式工作区（并排/叠加/差异/闪烁）
    ├── image_view.py       QGraphicsView 画布：缩放/平移/联动/框选
    ├── pair_list.py        配对列表（状态色、缩略图、筛选、排序）
    ├── compare_runner.py   线程池批量对比 + 结果缓存 + generation 校验
    ├── adb_dialog.py       ADB 截图对话框
    ├── export_dialog.py    导出选项
    ├── settings_dialog.py  首选项
    ├── about_dialog.py     关于（版本/开源说明/更新检查）
    ├── image_utils.py      PIL ↔ Qt 转换、混合
    └── style.py            深色主题 QSS 与配色
tests/test_e2e.py           端到端测试（offscreen）
```

## 已验证

- 配对、差异精度（区域 bbox 与像素计数）、忽略区域、尺寸三种策略、容差边界
- 批量导出目录结构与 CSV
- UI 全流程：导入 → 后台对比 → 四模式切换 → 忽略区域重算 → 项目保存/加载
- 真实车机（2560×1440，DesaySV）ADB 截图，连续两次静态截图 0 差异误报，全图对比约 325 ms
- PyInstaller 打包产物启动验证

运行测试：

```bat
set QT_QPA_PLATFORM=offscreen
"%LOCALAPPDATA%\Programs\Python\Python39\python.exe" tests\test_e2e.py
```

> `testdata/A`、`testdata/B` 为演示用合成图，可自行删除或替换。