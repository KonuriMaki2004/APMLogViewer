# 轨迹地图 3D 视图方案（低空 / 纯视觉姿态与高度异常分析）

> 状态：**阶段 1 + 阶段 2 已完成**（2026-12-02），已重新打包并覆盖桌面安装目录
> 适用工程：`apmlog/`（APMLogViewer）
> 场景：5 km 以内短航线、室内/厂区纯视觉测试、炸机复盘
> 约束：不新增 pip 依赖、不改 `TrackMapWidget` 公开 API、`offscreen` 可测、无 OpenGL 环境优雅降级

---

## 1. 现状核对（实测）

| 事实 | 证据 |
| --- | --- |
| Python 3.14.7 / PySide6 6.12.0，`QtOpenGL`、`QtOpenGLWidgets` 可用 | `.venv\Scripts\python.exe -c` 实测 |
| `QOpenGLFunctions_3_3_Core` / `QOpenGLShaderProgram` / `QOpenGLBuffer` / `QOpenGLTexture` / `QOpenGLVertexArrayObject` 均存在 | 同上 |
| **`PySide6.QtOpenGL` 不导出 `GL_*` 常量**（`dir()` 中 0 个） | 实测；渲染器改用整型枚举常量表 |
| `QT_QPA_PLATFORM=offscreen` 下 `QOpenGLWidget.isValid() == False`，`initializeGL`/`paintGL` 不被调用 | 实测最小样例 |
| `TrackMapWidget` 是单页 QGraphicsView，公开 API 有 `set_tracks/set_track/set_events/set_regions/set_attitude/set_altitude/set_battery/set_track_follow/set_playback_follow/set_playhead/set_time/set_gauges_visible/fit_to_track/on_key/export_png/state/zoom`，信号 `timeChanged/sourceChanged/trackVisibilityChanged` | `apmlog/ui/trackmap.py` |
| 轨迹对象 `TrackResult` 已同时带 `t/lat/lon/alt/e/n/u/speed/origin/home/key/label` | `apmlog/core/model.py:263` |
| 全量参数入口 `store.params() -> dict[str, tuple[float, Optional[float]]]`，另有 `store.param(name)` | `apmlog/core/store.py:299` |
| 瓦片仓库 `TileStore.tile_ready(source, z, x, y, pixmap)`，内存 LRU + 磁盘缓存 + 失败退避 + 离线降级 | `apmlog/ui/_tiles.py` |
| 经纬度换算/GCJ-02 正反变换/ENU 近似投影已具备 | `apmlog/ui/_tilemath.py` |
| 设置项一律标量，`_clean()` 按默认值类型收敛，未知键前向兼容；`RETIRED_KEYS` 含 `gauge_3d` | `apmlog/ui/settings.py` |
| 设置对话框无滚动区，窗口按内容 `sizeHint` 开尺寸（用户要求不出现滚动条） | `apmlog/ui/settings.py:676` |

### 1.1 已有的可复用资产

- `TrackResult` 的 `e/n/u` 就是局部 ENU（米）；`kind='geodetic'` 时仍有 `e/n/u`，所以 3D 视图**不需要再算一遍投影**，直接吃 `e/n/u`。
- `TrackLegendPanel` 的勾选状态是"哪几条轨迹要画"的唯一真源，3D 直接复用它，不另建一套。
- `GaugePanel` / `TrackDiffPanel` / 播放条全部留在 2D 页与主窗，3D 页只替换"画布"这一层。
- `TileStore` 已经是 GUI 线程回调、可离线、可失败退避，3D 地面纹理直接复用，**不新增网络栈**。

---

## 2. 总体设计

### 2.1 结构（阶段 1）

```
TrackMapWidget (对外 API 不变)
├── 顶部视图条： [2D] [3D]  + 状态提示
├── QStackedWidget
│   ├── page2d (已有全部内容，原样)
│   │   ├── _MapView(QGraphicsView)      ← self.view 保持不变
│   │   └── status QLabel
│   └── page3d (首次切到 3D 时才创建)
│       └── TrackMap3DView(QOpenGLWidget)
│           ├── GL 画布（地面/轨迹/垂线/事件/机型）
│           ├── 3D 工具栏（机型/着色/相机/地形/垂线）
│           └── HUD 覆盖层（模式、自动识别依据、比例尺、操作提示）
└── 覆盖层（仍挂在 self.view.viewport()）：GaugePanel / TrackLegendPanel / TrackDiffPanel
```

- 默认仍进 2D；`map3d_default_view` 可改为 3D 或"记住上次"。
- 3D 页懒创建：第一次切换才 `new TrackMap3DView`，避免无 3D 需求时付 OpenGL 初始化代价。
- **降级**：`TrackMap3DView` 在 `showEvent` 检查 `isValid()`；失败时发 `failed(reason)`，`TrackMapWidget` 立即切回 2D、在状态栏与占位提示里写明原因（含 offscreen/驱动缺失），并记住"本进程 3D 不可用"避免反复尝试。

### 2.2 坐标系

- 场景坐标：**局部 ENU，单位米**，X=东、Y=北、Z=上（与 2D 本地模式的 `y 向上` 一致，避免二次翻转）。
- 相机：球坐标轨道相机，`target`(ENU) + `distance` + `yaw`(自北顺时针) + `pitch`(仰角)。`up` 默认 +Z；`pitch>89°` 改用 +Y（北）作 up，避免 lookAt 退化。
- 模型坐标：X=右翼、Y=机头、Z=上（yaw=0 时机头朝北）。姿态换算：
  - `yaw`（0=北，顺时针为正）绕 +Z；
  - `pitch`（抬头为正）绕 +Y 取负号（右手系下 +Y 旋转把 +X 压向 -Z）；
  - `roll`（右翼下沉为正）绕 +X 取负号。
  - 该换算在 `_gl_math.rotation_enu()` 中单测：yaw=90 → 机头指东；pitch=+10 → 机头抬高；roll=+10 → 右翼降低。

### 2.3 数据流（单向）

```
store(reader) → app.py → TrackMapWidget（唯一数据汇聚点）
                         ├─ 2D：现有链路不变
                         └─ 3D：_sync_3d_*() 推送快照
                                  ├─ 轨迹（e/n/u/t/speed/颜色/可见）
                                  ├─ 姿态（ATT/ANG）
                                  ├─ 事件（ENU + severity + t）
                                  ├─ 游标时刻
                                  └─ 参数（store.params()，用于机型自动识别）
```

3D 视图**不读 store、不读 app**，只接收快照；这样它可以在测试里独立构造。

---

## 3. 模块划分

| 新文件 | 职责 | 行数量级 |
| --- | --- | --- |
| `apmlog/ui/_gl_math.py` | 4×4 矩阵（行主序）、透视/lookAt/绕轴旋转/投影/反投影、`OrbitCamera`、拾取。纯 numpy，可单测 | ~200 |
| `apmlog/ui/model3d.py` | 程序化机型网格（quad_x/quad_h/quad_plus/hexa_x/octa_x/plane/vtol/arrow）、机型注册表、`detect_model(params)` 自动识别 | ~500 |
| `apmlog/ui/trackmap3d.py` | `TrackMap3DView(QOpenGLWidget)`：GL 资源、批次上传、地面纹理拼接、轨迹/垂线/事件/机体绘制、相机交互、HUD、3D 工具栏、降级 | ~1200 |
| `apmlog/docs/3D_MAP_PLAN.md` | 本文 | — |
| `tests/test_map3d.py` | 数学/识别/降级/设置/兼容性单测 | ~300 |

改动文件：

| 文件 | 改动 |
| --- | --- |
| `apmlog/ui/trackmap.py` | 顶部视图条 + `QStackedWidget`；新增 `set_view_mode/view_mode/apply_3d_settings/set_params/model_info`；把既有 setter 转发给 3D；`state()` 增加 `view_mode`/`view3d` |
| `apmlog/ui/settings.py` | `DEFAULTS`/`RANGES` 增加 `map3d_*`；`SettingsDialog` 增加「3D 地图」组；`_clean` 支持枚举型字符串键 |
| `apmlog/app.py` | 载入日志后 `map.set_params(store.params())`；`map3d_*` 设置变更转发 `map.apply_3d_settings()`；状态栏提示 3D 降级 |
| `packaging/apmlogviewer.spec` | 阶段 2 核对 QtOpenGL 收集（阶段 1 仅记录） |

---

## 4. 3D 视图功能与实现要点

### 4.1 场景元素

| 元素 | 实现 | 说明 |
| --- | --- | --- |
| 地面（本地/无 GPS） | 自适应米制网格：步长按包围盒从 1/5/10/25/50/100/500/1000 m 选，主网格 5 细 1；原点 ENU 三轴 | 服务室内/厂区测试 |
| 地面（有 GPS ≤5 km） | `TileStore` 拼接包围盒影像 → `QOpenGLTexture` 贴到 8×8 网格（为阶段 2 DEM 留网格） | GCJ-02 源按角点反算，误差 < 数米/5 km |
| 轨迹 | 每条轨迹独立 `LINE_STRIP`，按轨迹色或高度/速度渐变（`ramp_color` 同款色带）；抽稀 ≤4000 点 | 多源高度分层直观可见 |
| 高度垂线 / 幕墙 | 每 N 点从轨迹点到地面画竖线；"幕墙"模式用 `TRIANGLE_STRIP` 半透明四边形 | 强化低空离地感知 |
| 地面投影线 | 轨迹在 z=地面 的投影折线（暗色） | 与垂线配合读水平位移 |
| 事件/告警钉子 | 竖杆 + 顶部三轴十字 + 地面圆点，按 `SEV_COLORS` 着色；点击拾取 → `timeChanged` | 与主时间轴联动 |
| 机体 | 程序化网格，位置=游标处轨迹点，姿态=ATT/ANG；机头用亮色锥体 + 前向轴线 | 醒目机头朝向 |
| 机体三轴 | 红(X 前)/绿(Y 右)/蓝(Z 上) 线段，长度随机体尺寸 | 可关 |
| 速度矢量 | 由相邻点差分得到 ENU 速度，画箭头（默认关，设置可开） | 阶段 1 预留 |

### 4.2 相机

| 模式 | 行为 |
| --- | --- |
| `orbit` 自由轨道 | 左键拖拽旋转（yaw/pitch），右键/中键拖拽平移 target，滚轮缩放 distance |
| `follow` 跟随 | target 跟随游标点，朝向保持用户设置 |
| `chase` 追踪 | target = 游标点前方少量偏移；yaw = 航向 + 180°（机尾后方）；pitch 固定 -15° |
| 快捷视角 | 俯视（pitch 89.9，北朝上）、东向侧视（yaw 90，pitch 0）、北向侧视（yaw 0，pitch 0）、等轴测（yaw -45，pitch 35） |

切换 `follow/chase` 时以当前轨迹点初始化，避免相机从原点飞过去。

### 4.3 着色

- `track`：每条轨迹用 `TRACK_COLORS` 固定色（与 2D 图例一致）。
- `alt` / `speed`：顶点色按 `ramp_color` 归一化；归一化范围取可见轨迹并集。
- 主轨迹在 `track` 模式下可保留"高度渐变"语义（与 2D 主轨迹一致）。

### 4.4 交互细节

- 左键点击（位移 < 3 px）→ 命中事件钉子（屏幕距离 ≤ 14 px）优先，其次轨迹点；命中发 `timeChanged(t)`。
- 滚轮：`distance *= 0.9^(±1)`，夹在 `[extent*0.05, extent*20]`。
- 键盘：`F` 适配全局、`1/2/3/4` 四视角、`+/-` 缩放。
- 双击：切换 `follow`。

### 4.5 HUD

- 左上：`地理模式 / 本地模式`、当前 3D 机型 + **自动识别依据**（如 `FRAME_CLASS=1（四轴）、FRAME_TYPE=1（X 型）`）、可见轨迹数、着色方式。
- 左下：比例尺（按相机距离与视口高换算 m/px，取整 1/2/5）。
- 右下：`左键旋转 · 右键平移 · 滚轮缩放 · F 适配`。
- HUD 用普通子控件 + QPainter，不依赖 GL 字体渲染。

---

## 5. 机型自动识别（`model3d.detect_model`）

输入：`store.params()`（名称 → (值, 默认值)）。

判定顺序（ArduPilot 标准参数）：

1. `Q_ENABLE > 0.5` → **vtol**；机体按 `Q_FRAME_CLASS`/`Q_FRAME_TYPE` 继续细分（1→quad_x/quad_h/quad_plus，2→hexa_x，3/4→octa_x）。
2. `FRAME_CLASS`：
   - `1` 四轴；`FRAME_TYPE`：`0`→`quad_plus`，`3`/`18`→`quad_h`，其余（1/2/10/11/12/16/17…）→`quad_x`。
   - `2` 六轴 → `hexa_x`（`FRAME_TYPE=0` 时标注"按 X 型近似"）。
   - `3`/`4` 八轴 → `octa_x`。
   - `5` Y6 → `hexa_x`（标注近似）；`6`/`11`/`13` 直升机、`7` 三轴 → `arrow` 并说明"无对应内置机型"。
   - `0`（未定义）→ 继续往下判。
3. 固定翼特征键：`TECS_*`、`PTCH2SRV_*`、`RLL2SRV_*`、`ARSPD_TYPE`、`KFF_*` 任一存在（且无 `FRAME_CLASS`）→ **plane**。
4. 兜底 → **arrow**，依据写"未找到 FRAME_CLASS/Q_ENABLE，按通用箭头显示"。

输出：

```python
@dataclass(frozen=True)
class ModelGuess:
    model_id: str      # 'quad_x' ...
    label: str         # 中文名
    auto: bool
    basis: str         # 给 UI 直接显示的依据
    evidence: dict[str, float]   # 参与判定的参数原值
```

**手动选择**：`map3d_model` 为具体 id 时跳过识别，HUD 显示"手动指定"；为 `auto` 时每份日志重新识别。

**扩展接口**：`model3d.register_model(spec, builder)`，外部模型只需给出 `Mesh(tris, lines)`；`MODELS` 为有序注册表，UI 下拉自动跟随。

---

## 6. 设置项（全部 `map3d_` 前缀）

| 键 | 类型 | 默认 | 范围/枚举 | 说明 |
| --- | --- | --- | --- | --- |
| `map3d_default_view` | str | `"2d"` | `2d`/`3d`/`last` | 打开日志时的默认视图 |
| `map3d_last_view` | str | `"2d"` | `2d`/`3d` | "记住上次"用 |
| `map3d_model` | str | `"auto"` | `auto` + 内置机型 id | 3D 机型 |
| `map3d_model_scale` | float | `1.0` | 0.2–5.0 | 模型缩放倍率 |
| `map3d_color` | str | `"track"` | `track`/`alt`/`speed` | 着色方式 |
| `map3d_camera` | str | `"orbit"` | `orbit`/`follow`/`chase` | 默认相机 |
| `map3d_drop_lines` | bool | `True` | — | 高度垂线 |
| `map3d_body_axes` | bool | `True` | — | 机体三轴 |
| `map3d_speed_vector` | bool | `False` | — | 速度矢量 |
| `map3d_rfnd_profile` | bool | `True` | — | RFND 地面剖面（阶段 2） |
| `map3d_terrain` | bool | `False` | — | DEM 真实地形（阶段 2） |
| `map3d_terrain_anchor` | bool | `True` | — | 起飞点贴地锚定（阶段 2） |
| `map3d_terrain_exag` | float | `1.0` | 1.0–5.0 | 地形夸张（阶段 2） |
| `map3d_z_offset` | float | `0.0` | -50–50 m | Z 偏移微调（阶段 2） |
| `map3d_dem_url` | str | `"https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"` | — | DEM 瓦片源（阶段 2） |

- 修改即 `Settings.set()` 落盘 + `changed`；`app.py` 统一转给 `map.apply_3d_settings()`。
- 阶段 1：`map3d_terrain*` / `map3d_rfnd_profile` 控件曾置灰并标注"阶段 2 启用"；
  阶段 2 已全部解禁并接通实时生效。
- 不动 `RETIRED_KEYS`（`gauge_3d` 保持退役）。

---

## 7. 阶段划分与验收

### 阶段 1（本轮）

1. `_gl_math` + `model3d` + `trackmap3d` + `trackmap` 视图切换 + `settings` 页 + `app` 接线。
2. 功能：ENU 网格/影像地面、多轨迹 3D、垂线/幕墙、投影线、事件钉子与点击联动、三种相机 + 四视角、多机型程序化模型、参数自动识别、手动选择、HUD、降级。
3. 验收：
   - `QT_QPA_PLATFORM=offscreen` 下构造/切换/喂数据/关闭全程不抛异常，自动回退 2D；
   - 3D 不可用时状态栏与占位提示有明确原因；
   - `pytest` 全量通过（含既有 `test_trackmap_local` / `test_multitrack_ui` / `test_settings` / `test_app_load`）；
   - `TrackMapWidget` 公开 API 与信号签名不变。

### 阶段 2（已完成）

1. `_dem.py`：Terrarium PNG 高程解码、独立 `TileStore`（`tiles/dem`）磁盘缓存、
   36 瓦片上限的 z 级选择、12 s 超时/离线回退平面。
2. 3D 地形网格（平面 8×8 / DEM 40×40）、起飞点贴地锚定、夸张倍率、Z 偏移；
   GCJ-02 底图与 WGS-84 DEM 按角点反算分别对齐。
3. `RFND`/`TERR` 真实地面剖面（`u - dist` / `u - height` / `terr_alt - home_alt`），
   工具栏与设置页双开关。
4. `packaging/apmlogviewer.spec` / `apmlogviewer-linux.spec` 补齐新模块 hiddenimports，
   Windows onedir 重新构建并覆盖安装。

验收：

- `pytest` 全量：**1105 passed, 3 skipped, 23 subtests passed**（584.99 s）；
- 打包产物：149.2 MB，PYZ 内含 `trackmap3d` / `mapcolors` / `_gl_math` / `model3d` / `_dem`；
- `build.py smoke`：GUI 正常拉起并以 WM_CLOSE 退出，rc=0；
- 安装目录覆盖后启动：窗口标题正确，正常关闭 rc=0。

---

## 8. 测试矩阵

| 用例 | 断言 |
| --- | --- |
| `test_glmath_perspective_lookat` | 原点投影到屏幕中心；前方点深度 <1；相机 eye 方位符合 yaw/pitch |
| `test_rotation_semantics` | yaw 90 → 机头 +X 变 +Y；pitch +10 → 机头 z>0；roll +10 → 右翼 z<0 |
| `test_detect_model_quad_x/h/plus/hexa/octa/plane/vtol/fallback` | 参数 → 机型 + 依据文本含关键参数名 |
| `test_detect_model_empty` | 空参数 → `arrow`，不抛异常 |
| `test_models_build` | 8 个内置机型网格非空、顶点有限、包围盒合理 |
| `test_3d_view_offscreen_degrades` | `TrackMap3DView` 构造 + show → `gl_available()` False + `failed` 信号；`set_scene/set_time/close` 不崩 |
| `test_trackmap_switch_3d_fallback` | `set_view_mode("3d")` → 自动回 2D、状态含原因；`state()["view_mode"]` 一致 |
| `test_trackmap_api_backward_compat` | 既有 setter 仍可调用；`self.view` 仍是 QGraphicsView；`set_time` 不发 `timeChanged` |
| `test_settings_map3d_roundtrip` | 新键落盘/夹取/恢复默认；对话框有「3D 地图」组控件 |
| `test_scene_arrays` | 多轨迹 ENU 分层、事件 ENU 插值、垂线端点落在地面 |
| `test_export_png_fallback` | 2D 导出仍工作 |

---

## 9. 风险与对策

| 风险 | 对策 |
| --- | --- |
| 无硬件 OpenGL / offscreen | `isValid()` 检查 + `failed` 信号 + 切回 2D；GL 调用全部 try/except，绝不向 UI 线程抛 |
| `QtOpenGL` 不导出 `GL_*` | `trackmap3d.GL` 常量表（标准枚举值），集中定义 |
| 3D 代码在本机无法真机渲染验证 | 几何/相机/拾取全部纯函数化并单测；GL 上传层保持最小、逐调用日志；交付说明中标注"渲染需有 GL 的桌面环境复核" |
| 设置页无滚动，新增组可能超高 | 新组用紧凑 7 行（合并复选）；`_size_to_content()` 仍受屏幕 94% 限制 |
| GCJ-02 底图与 WGS-84 轨迹错位 | 用角点反算 + 8×8 网格插值（5 km 内误差 < 数米）；HUD 标注底图基准 |
| 多轨迹不同 origin | 统一以主轨迹 `origin` 为场景原点；`e/n` 直接采用 reader 结果，不重算 |
| 大量点导致掉帧 | 每条轨迹抽稀 ≤4000；垂线每 N 点；批次按需重建，`set_time` 只更新机体矩阵 |
| 关闭顺序导致 GL 资源析构崩溃 | `closeEvent` 中 `makeCurrent/deleteLater` 后 `doneCurrent`；`TrackMapWidget.closeEvent` 先关 3D 再关瓦片 |

---

## 10. 变更与回滚

- 新增文件独立，`trackmap.py` 的改动集中在布局构建与转发；删除 3D 页即可回到原 2D。
- `state()` 只增键不改旧键；`view_mode` 默认 `2d`，不改变任何既有行为。
- 设置键全为新前缀，旧 `settings.json` 读入不受影响；`gauge_3d` 继续退役。

---

## 11. 阶段 1 落地结果（2026-12-02）

新增：

- `apmlog/ui/mapcolors.py`（色带/严重度配色抽离，打破 2D↔3D 循环 import）
- `apmlog/ui/_gl_math.py`（4×4 矩阵、轨道相机、投影/拾取）
- `apmlog/ui/model3d.py`（8 种程序化机型 + `detect_model` + `register_model` 扩展点）
- `apmlog/ui/trackmap3d.py`（`TrackMap3DView`：GL 3.3 渲染、影像/网格地面、多轨迹、垂线、事件钉子、机体、相机、HUD、降级）
- `tests/test_map3d.py`（27 项）

修改：

- `apmlog/ui/trackmap.py`：顶部 2D/3D 切换条 + `QStackedWidget`，3D 懒加载；
  `set_view_mode/view_mode/apply_3d_settings/apply_default_view/set_params/model_info`；
  既有 setter 全部转发；`state()` 增加 `view_mode` / `view3d`。
- `apmlog/ui/settings.py`：`DEFAULTS` / `RANGES` / `_clean` 增加 15 个 `map3d_*` 键；
  新增「3D 地图（轨迹地图页）」设置组；阶段 2 项置灰并写明原因。
- `apmlog/app.py`：载入日志后喂 `store.params()` 并按设置决定默认视图；
  `map3d_*` 设置变更实时转发；状态栏跟随 2D/3D 切换。

验收：

- 全量 `pytest`：**1087 passed, 3 skipped, 23 subtests passed**；
  随后 GL 上下文收尾改动（`makeCurrent` 收口）之后，地图/设置/播放/加载相关的
  **200 项回归再次通过**。
- `offscreen` 下 3D 视图 `isValid()==False` → 自动回退 2D，状态条给出原因，不崩。
- 设置对话框 `sizeHint` 高度约 928 px（1080 屏可整页放下，无滚动条）。
