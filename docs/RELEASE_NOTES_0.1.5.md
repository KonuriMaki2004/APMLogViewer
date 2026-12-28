## APMLogViewer 0.1.5 —— Windows x64

ArduCopter DataFlash（`.BIN`）日志分析工具，面向 **Copter 4.6.x / 4.7.x**。
本版带来**现代化浅/深色桌面 GUI 重构与微动效**、**2D 地图左下角实时双摇杆杆量显示**、**设定航线（CMD）推算与实机偏航对比（XTE）**、**3D 地形全貌展示**、**统一 CLI 与本机实时 GUI RPC 接口**，并加入 **SD 卡损坏 `TimeUS` 解析防护**。

### 本版新增与改进

#### 1. 地图左下角实时双摇杆杆量显示
- 在 2D 地图左下角高度计右侧新增半透明双摇杆浮层（对称白色虚线十字 + 双层白色同心圆环指示点），随回放游标实时同步日志中的 `RCIN` 四通道杆量；
- 自动读取 `RCMAP_*` 映射与 `RC{n}_MIN / TRIM / MAX / REVERSED`（兼容旧版 `RC{n}_REV`）参数，遵循 ArduCopter 俯仰推拉极性；
- 支持 **右键一键切换美国手（Mode 2）/ 日本手（Mode 1）**、悬停查看实时百分比与原始 PWM 数值、随仪表折叠/隐藏联动，窄视口下自动避让右下角版权条。

#### 2. 现代桌面 GUI 重构与流畅微动效
- 全新浅色 / 深色双套设计令牌与精细化 QSS，顶栏重构为简洁命令栏 + 居中带平滑滑动高亮胶囊的分段导航栏（含告警计数徽标与一键日/夜主题切换）；
- 左侧日志/通道边栏支持平滑折叠展开（`Ctrl+B`）；加载遮罩升级为 60fps 矢量弧形旋转环；3D 预设视角切换加入 `OutCubic` 平滑飞移；修复「轨迹差异」多行页脚下的高度裁切问题。

#### 3. 设定航线（CMD）推算与实机偏航对比
- 依据日志 `CMD` 航点与 `WPNAV_*` / `WP_*` 拐弯参数推算 `AC_WPNav` 圆角、样条与循环航线，作为 **`设定航线 (CMD)`** 可选项显示在地图右上角「轨迹」勾选栏；
- 与实机轨迹（POS / GPS / VISP / XKF1）同时勾选时，在「轨迹差异」面板自动按 `AUTO` 航段计算水平偏航距（Cross-Track Error, XTE）。

#### 4. 3D 地形全貌扩展
- 扩展 3D 模式下的地形与卫星影像底图覆盖范围，不再局限为轨迹周围孤立小块，支持完整地形全貌观察。

#### 5. 统一 CLI 与本机实时 GUI RPC
- 新增与主程序共享 `_internal` 运行时的同步命令行工具 `apmlog-cli.exe` / `apmlog.cmd`，支持离线日志分析（`scan / stats / params / channels / series / events / alerts / track`）与外部插件无头导出（`plugin list / export`）；
- 桌面端内置本机回环 HTTP/JSON RPC 服务（`127.0.0.1:18427`，会话随机 Bearer Token 鉴权），支持通过 `apmlog gui` 实时操控运行中的窗口（打开日志、定位/缩放/播放、切换标签与 2D/3D 视角、截屏与调用插件导出）。

#### 6. SD 卡损坏 `TimeUS` 解析防护
- 缓存版本升级至 `SCHEMA_VERSION = 5`，增加时间戳物理量程检验与连续帧跳变/重启确认，过滤 SD 卡坏块导致的畸变 `TimeUS` 帧，避免整份日志时长异常膨胀。

### 产物（Windows x64）

| 平台 | 文件 | 大小 | sha256 |
| --- | --- | ---: | --- |
| Windows x64（安装版） | `APMLogViewer-0.1.5-win64-setup.exe` | 53,978,657 B | `1816474819b23204a02a81d6050427f25e1ed421d77fedb643b1a9df9b317642` |
| Windows x64（绿色包） | `APMLogViewer-0.1.5-win64.zip` | 74,138,497 B | `778b8730ac97d7eefb3bca1286b263c0e4cfeb75ad2bd1ea083bb4df41e384fe` |

同名 `.sha256` 用于校验。安装包与绿色包均已内置 `APMLogViewer.exe`、`apmlog-cli.exe` 与 `apmlog.cmd`。

### 安装

- **Windows**：双击 `APMLogViewer-0.1.5-win64-setup.exe` 安装（沿用同一 `AppId`，可直接覆盖旧版升级），或解压 `APMLogViewer-0.1.5-win64.zip` 运行 `APMLogViewer\APMLogViewer.exe`。

### 说明

- Windows 安装包未做商业代码签名，SmartScreen 首次启动可能弹出提示。
- Ubuntu / macOS 0.1.5 二进制包暂未随本次发布附带，源码与打包规格（`packaging/apmlogviewer-linux.spec`、`packaging/apmlogviewer-macos.spec`）已同步更新。
