## APMLogViewer 0.1.4 —— Windows x64（安装版 + 免安装绿色包）

ArduCopter DataFlash（`.BIN`）日志分析工具，面向 **Copter 4.6.x / 4.7.x**。
本版新增**原生 OpenGL 3D 轨迹地图与机身姿态实时回放**、**DEM 真实地形与机载测距地面剖面**、**地图仪表实时功率读数**，并同步重构**设置页双分页布局**与 **3D KMZ/KML 导出**。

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
  - 新增右上角图例色条、3D 旋转指北针、中心深度比例尺、天空渐变背景与可折叠左上信息块；
  - 3D 工具栏新增 **截图 PNG** 与 **导出 KMZ/KML**（可直接用 Google Earth Pro / 奥维互动地图打开）。

#### 2. 地图仪表实时功率与设置页升级
- **左下角仪表新增实时功率读数**（`P = U × I`，缺值或零值不误报，面板宽度自适应）。
- **设置对话框改为无滚动条双分页**（「常规与告警」+「地图与 3D」），集中管理 21 项 3D 视图/机型/地形/回放参数，窗口居中并严格限制在可用桌面范围内不溢出。
- **播放进度读数澄清**：非 0 起算日志显式标注区间起止 `播放 t=...（t_start–t_end） xx%`。

### 验证结果

- 3D / DEM / 数学导出 / 设置 / 告警 / 播放回归测试：**168 passed**；最终收尾复跑 3D 核心测试 **62 passed**。
- 真机 GPU OpenGL 3.3 Core（`APMLOG_GL_DEBUG=1`）实测：**0 条 GL 错误、0 条警告**，本地网格、Esri 卫星贴图、40×40/64×64 DEM 地形、彗尾回放、双分页设置窗口均目视验证通过。

### 产物

| 文件 | 大小 | sha256 |
| --- | --- | --- |
| `APMLogViewer-0.1.4-win64-setup.exe` | 45,295,796 B | `faf03bb20689a62bf7be97be78750d13356fb33cc667fa25ef67ceb74dcb8562` |
| `APMLogViewer-0.1.4-win64.zip` | 65,312,920 B | `7a6e4645e73ba335e52214f3e4ab04d0b21f39aa659623b1b935cae38119526d` |

同名 `.sha256` 用于校验。

### 安装

- **安装版**：双击 `APMLogViewer-0.1.4-win64-setup.exe`，按当前用户安装（`%LOCALAPPDATA%\Programs\APMLogViewer`），沿用同一 `AppId`，可直接覆盖旧版升级；卸载走 Windows「应用和功能」。
- **绿色包**：解压 `APMLogViewer-0.1.4-win64.zip`，运行 `APMLogViewer\APMLogViewer.exe`。

### 其他平台说明

- **Ubuntu（`.deb` / `.tar.gz`）**：本版暂仅发布 Windows x64 产物，Linux 打包配置（`packaging/apmlogviewer-linux.spec` 与 `packaging/build_deb.sh`）已同步更新至 0.1.4，Ubuntu 产物将于后续环境调整后补发；
- **macOS**：待 `wsm`（Windows Subsystem for macOS）环境安装完成后再进行打包测试与补发；
- Windows 安装包未做代码签名，SmartScreen 可能提示“未知发布者”。
