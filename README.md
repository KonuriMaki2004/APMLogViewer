# APMLogViewer

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-blue.svg)](LICENSE)

ArduCopter 飞行日志（DataFlash `.BIN`）分析工具。面向 **Copter 4.6.x / 4.7.x**版本固件，
具体功能为运行轨迹绘制、曲线绘制、告警信息、参数查询、下载日志。

当前版本 **0.1.5**（2026-12-28）。

## 功能

**轨迹地图（2D / 3D）**
- 2D 平面地图（OSM / ESRI / 高德，高德自动 GCJ-02 纠偏）与本地瓦片缓存
- 3D 局部 ENU 视图（原生 OpenGL 3.3 Core，按需懒加载、无 GL 自动回退 2D）：支持 DEM 真实地形全貌扩展（Terrarium 瓦片缓存、起飞点贴地锚定、夸张倍率与穿地告警）、`RFND`/`TERR` 雷达定高真实地面剖面、8 种内置 3D 机型（按日志参数自动匹配或手动切换）姿态实时回放、平滑预设飞移、彗尾回放、多标量着色、CMD 规划航线、截图 PNG 与 KMZ/KML 导出
- 多轨迹叠加：EKF 融合位置 `POS`、原始 GPS、EKF 状态、视觉位置 `VISP` 以及由航点与参数推算的 **`设定航线 (CMD)`**
- 无 GPS 日志自动退回本地 ENU 显示（3D 下提供自适应米制网格）
- 轨迹播放：随播放头逐点绘制，「全部轨迹显示」/「地图跟随」
- 轨迹差异：勾选多条轨迹时，右上角按「单航线（逐对）」与「总体」给偏差百分比；勾选 `设定航线 (CMD)` 时自动按 `AUTO` 航段计算实机到设定航线的水平偏航距（XTE）
- 左下角罗盘 / 姿态球 / 高度计 + 电压 / 电流 / 实时功率读数 + **半透明双摇杆杆量实时显示**（按 `RCMAP_*` 与 `RC*_MIN/TRIM/MAX/REVERSED` 自动归一化，右键切换美国手/日本手）

**界面与交互**
- 现代化浅色/深色设计主题一键切换，顶栏居中分段导航胶囊（含平滑过渡与告警徽标），可折叠左侧边栏（`Ctrl+B`）

**CLI 与本地实时 GUI RPC**
- 内置同步控制台 CLI（`apmlog` / `apmlog-cli.exe`）支持离线日志查询、插件无头导出，以及通过本机回环 HTTP/JSON RPC（`127.0.0.1:18427`，会话随机 Token）实时操控已打开的桌面窗口

**曲线**
- 单道多曲线叠加（每次叠加一条独立胶囊图例），空通道自动灰显
- Y 轴 1%–99% 稳健取值 + 15% 余量，双击 Y 轴恢复全量程
- 工具栏「叠加绘制」：把树里选中的通道变成新道，或叠到已有道上
- 12 组曲目预设（振动 / 姿态 / 电池 / 位置 / 罗盘 / IMU / PID / 供电 / EKF / 遥控 …），
  视图记忆持久化

**判断与告警**
- 振动：分级阈值（默认警告 30 m/s²），曲线徽标 + 时间线色带 + 地图
- 电池：**按单芯电压判定**，电芯数自动识别（`BATT_ARM_VOLT`、电压峰值、日志元数据）
  也可手动设置；默认 3.3 V 警告 / 3.1 V 严重
- 剩余电量百分比（RemPct）**不参与判定**——电压推出来的估计值，用它判据等于二次推导

**时间线**
- 飞行模式色带：同一模式在所有时间段同色，默认色阶按操作难度从青绿到红、
  三级明度循环；色块可在设置里逐个改、即时生效、可一键还原
- 相邻两色过近时自动加粗分段描边

**参数**
- 参数表浏览 / 搜索 / 导出，支持全量导出与「只导改动」（与出厂默认值比对）

**飞控连接（只读）**
- USB 串口 / TCP / UDP 连接，扫描日志列表、批量下载
- 只发 `HEARTBEAT` / `PING` / `LOG_REQUEST_*` / `PARAM_REQUEST_READ`；
  **写操作路径已删除**（不是隐藏），不会 `PARAM_SET` 或 `COMMAND_LONG`

## 安装（Ubuntu 24.04）

Ubuntu 24.04：`sudo apt install ./APMLogViewer-0.1.2-amd64.deb`（[下载 .deb](https://github.com/KonuriMaki2004/APMLogViewer/releases/download/apmlog-viewer-v0.1.2/APMLogViewer-0.1.2-amd64.deb)，内置 Python/Qt，无需系统 Python 包）

## 环境

Python 3.14（实测 3.14.7），依赖见 `requirements.txt`：

```
PySide6-Essentials 6.12.0
pyqtgraph          0.14.0
pymavlink          2.4.50
pyserial           3.5
numpy              2.5.4
duckdb             1.5.6
PyYAML             6.0.3
```

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt
```

## 运行

```bash
.venv/Scripts/python.exe run_gui.py                 # 空窗口
.venv/Scripts/python.exe run_gui.py <日志.BIN>       # 直接打开一个日志
.venv/Scripts/python.exe -m apmlog.cli <日志.BIN>    # 命令行看摘要
```

## 打包

```bash
.venv/Scripts/python.exe packaging/build.py build    # PyInstaller onedir → dist/APMLogViewer/
.venv/Scripts/python.exe packaging/build.py run --log <日志.BIN>   # 冻结包自检并出 PNG
```

## 测试

```bash
QT_QPA_PLATFORM=offscreen .venv/Scripts/python.exe -m pytest tests -q
```

全部组件都要求能在 `offscreen` 平台下构造并 `grab()` 成 PNG（CI 无显示器）。

## 目录

```
apmlog/
  core/       DataFlash 解析（reader，含损坏 TimeUS 防护）、缓存（store）、设定航线推算（mission）、数据模型、告警引擎、事件解码
  link/       飞控连接（只读）、日志下载、审计
  ui/         地图 / 曲线 / 时间线 / 仪表与双摇杆 / 动效组件 / 设置 / 各种对话框
  rpc.py      本机回环 HTTP/JSON 实时 GUI RPC 服务
  cli.py      离线分析 + 插件无头导出 + 实时 GUI 操控统一 CLI
  batch.py    批处理与评分（独立 CLI，不打包进 exe）
config/       默认阈值（alerts.yaml）
data/         报文/模式码本（含生成用的上游源码片段与 MANIFEST）+ knowledge/ 事件说明知识库
docs/         开发契约 CONTRACT.md（累计设计决策与踩过的坑）、CHANGELOG.md（按改动分节的变更日志）
packaging/    PyInstaller 打包脚本、spec 与 Inno Setup 安装脚本
tests/        单元测试（约 1100+ 个用例）
tools/        一次性核查脚本
```

## 说明

- 只支持 DataFlash `.BIN` 格式日志；`.tlog` / `.rlog` 暂不支持（等后续更新）
- 设置持久化在 `%LOCALAPPDATA%\APMLogViewer\settings.json`，
  视图记忆在 `views.json`，解析缓存同目录
- 本工程按「读日志不改日志、连飞控只读」设计，离线优先
