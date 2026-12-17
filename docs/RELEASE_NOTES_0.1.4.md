## APMLogViewer 0.1.4 —— Windows x64 / Ubuntu amd64 / macOS Apple Silicon（arm64）

ArduCopter DataFlash（`.BIN`）日志分析工具，面向 **Copter 4.6.x / 4.7.x**。
本版新增**原生 OpenGL 3D 轨迹地图与机身姿态实时回放**、**DEM 真实地形与机载测距地面剖面**、**地图仪表实时功率读数**，同步重构**设置页双分页布局**与 **3D KMZ/KML 导出**，并首次提供 **Windows / Ubuntu / macOS（arm64）三端全量安装包与绿色包**。

### 本版新增

#### 1. 轨迹地图 2D / 3D 视图与低空复盘能力
- **原生 OpenGL 3.3 Core 3D 局部 ENU 场景**（零新增重型依赖，不引入 `QtWebEngine`；默认 2D，首次点击 3D 按需懒加载，无 OpenGL 环境自动安全回退 2D）。
- **3D 机身姿态实时回放与自动机型匹配**：
  - 联动 `ATT/ANG` 姿态报文做平滑线性与最短角 yaw 插值（顺滑跨越 `359°→1°`）；
  - 内置 8 种程序化 3D 模型（四轴 X 型、四轴 H 型、四轴 + 型、六轴 X 型、八轴 X 型、固定翼、垂起固定翼、箭头/坐标系）并预留 `register_model()` 扩展口；
  - 自动读取日志全量参数（`FRAME_CLASS` / `FRAME_TYPE` / `Q_ENABLE` / `Q_FRAME_CLASS` / `Q_FRAME_TYPE` 等）匹配默认 3D 机型，也支持在工具栏和设置页手动切换；支持 `固定像素 / 放大倍率 / 真实尺寸` 三种尺寸模式。
- **真实地形（DEM）与低空参照系**：
  - 支持免费免 Key 的 Terrarium DEM 高程瓦片异步拉取与本地磁盘缓存（离线/超时自动退回平面影像）；支持起飞点贴地锚定、地形夸张倍率（1×–5×）、Z 偏移微调（±50 m），并对低于地形超过 2 m 的轨迹段标红提示；
  - 支持叠加日志中的 `RFND`（激光/毫米波定高雷达）与 `TERR` 机载地形反推的真实地面/障碍物剖面线；
  - 纯视觉 / 无 GPS 日志（`MODE_LOCAL`）自动提供自适应米制网格与 ENU 原点坐标轴。
- **可读性、分析与回放性能**：
  - 单 VBO + shader 时间裁剪与**彗尾回放**（播放推进零重建 VBO）；
  - 新增 **飞行模式 / 爬升率 / 振动（VIBE）/ 电池电压** 多标量着色、按米距抽稀的垂线与可选半透明高度帘幕、`CMD` 规划航线虚线与编号航点竖杆、起降点/Home 标记、悬停 tooltip；
  - 新增右上角图例色条、3D 旋转指北针（红/灰双向指针实时指向屏幕真实正北，下方标注 `视角 0–359° · 俯角`）、左上角机身实时航向与姿态读数（`飞控` / `地迹`）、中心深度比例尺、天空渐变背景与可折叠左上信息块；
  - 3D 工具栏新增 **截图 PNG** 与 **导出 KMZ/KML**（可直接用 Google Earth Pro / 奥维互动地图打开）。

#### 2. 地图仪表实时功率与设置页升级
- **左下角仪表新增实时功率读数**（`P = U × I`，缺值或零值不误报，面板宽度自适应）。
- **设置对话框改为无滚动条双分页**（「常规与告警」+「地图与 3D」），集中管理 21 项 3D 视图/机型/地形/回放参数，窗口居中并严格限制在可用桌面范围内不溢出。
- **播放进度读数澄清**：非 0 起算日志显式标注区间起止 `播放 t=...（t_start–t_end） xx%`。

#### 3. 3D 航向与视角修复
- 修复 3D 指北针 `N` 指针与相机注视方位相差 180° 的问题，并区分显示「视角方位（0–359°）」与「机身航向（飞控/地迹）」；
- 修复俯视预设切出时发生 180° 翻转的问题，并将默认等轴视角调整为西南望东北（与 2D 上北右东一致）；
- 机尾追踪与相机模式切换统一走最短角平滑插值并即时对齐机身。

### 验证结果

- **Windows x64**：3D / 航向回归单测 **47 passed**；真机 GPU OpenGL 3.3 Core（`APMLOG_GL_DEBUG=1`）实测等轴 / 俯视 / 机尾追踪（东向/北向）**0 条 GL 错误**。
- **Ubuntu amd64**：纯非 GL 数学与导出回归单测 **11 passed**，`.deb` 解包及 CLI 冒烟校验通过。
- **macOS arm64（Apple Silicon）**：5 组回归单测 **113 passed**；真机 `TrackMap3DView` OpenGL 3.3 Core 初始化通过；`.dmg` `hdiutil verify` 与 `.app` `codesign --verify --deep --strict` 校验通过。

### 产物

| 平台 | 文件 | 大小 | sha256 |
| --- | --- | ---: | --- |
| Windows x64（安装版） | `APMLogViewer-0.1.4-win64-setup.exe` | 45,292,641 B | `87dfa68e9d6a0bfd9c09b5ac040b3d941e8488895796a66c628a29e1ca0e51cd` |
| Windows x64（绿色包） | `APMLogViewer-0.1.4-win64.zip` | 65,356,501 B | `39979f0b4b9eed15e003104218b042f67015e94718551f0e83a73b6354ef4e82` |
| Ubuntu amd64（安装包） | `APMLogViewer-0.1.4-amd64.deb` | 60,270,104 B | `18f19449e4c106f31b331fa2d168f6ae6625bdc6ec2fe7aaf884abd618654e86` |
| Ubuntu amd64（绿色包） | `APMLogViewer-0.1.4-linux-amd64.tar.gz` | 86,496,290 B | `b94195398670fe5f9ba531eba295a9f8ffa2d9c62f61642b9333f3f2dcc8c089` |
| macOS arm64（镜像安装） | `APMLogViewer-0.1.4-macos-arm64.dmg` | 52,186,851 B | `ba68354053b6f8a3dc179a4d4a1c8ec67a2e28f5eba73fa8c06173c580bfad82` |
| macOS arm64（绿色包） | `APMLogViewer-0.1.4-macos-arm64.zip` | 45,011,031 B | `a049a05ceca79aa06d5a25feddaae7cb40b2cc416b38817c4d82ff191e4b5e34` |

同名 `.sha256` 用于校验。

### 安装

- **Windows**：双击 `APMLogViewer-0.1.4-win64-setup.exe` 安装（沿用同一 `AppId`，可直接覆盖旧版升级），或解压 `APMLogViewer-0.1.4-win64.zip` 运行 `APMLogViewer\APMLogViewer.exe`。
- **Ubuntu / Debian**：`sudo apt install ./APMLogViewer-0.1.4-amd64.deb`，或解压 `APMLogViewer-0.1.4-linux-amd64.tar.gz` 运行 `APMLogViewer/APMLogViewer`。
- **macOS（Apple Silicon）**：打开 `APMLogViewer-0.1.4-macos-arm64.dmg` 将 `APMLogViewer.app` 拖入「应用程序」，或解压 `.zip` 直接运行；首次打开若提示未公证，请在「系统设置 → 隐私与安全性」允许运行（或执行 `xattr -dr com.apple.quarantine /Applications/APMLogViewer.app`）。

### 说明

- Windows 与 macOS 安装包未做商业代码签名，SmartScreen / Gatekeeper 首次启动可能弹出提示。
