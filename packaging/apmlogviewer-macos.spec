# -*- mode: python ; coding: utf-8 -*-
"""APMLogViewer —— PyInstaller **macOS .app** 规格（Apple Silicon arm64 / Intel x86_64）。

与 Windows / Linux 保持同一套数据文件、隐藏导入与排除表，产出
``dist-macos/APMLogViewer.app``，由 ``packaging/build_macos.sh`` 封装为
``.dmg`` 安装镜像与 ``.zip`` 免安装压缩包。
"""
import os
import re
from pathlib import Path

PKG = Path(SPECPATH).resolve()
ROOT = PKG.parent
APP_NAME = "APMLogViewer"

_init_src = (ROOT / "apmlog" / "__init__.py").read_text(encoding="utf-8")
_m_ver = re.search(r'__version__\s*=\s*"([^"]+)"', _init_src)
APP_VERSION = _m_ver.group(1) if _m_ver else "0.0.0"

CONFIG_YAML = ROOT / "config" / "alerts.yaml"
CODEBOOK_JSON = ROOT / "data" / "codebooks" / "copter_4x.json"
KNOWLEDGE_JSON = ROOT / "data" / "knowledge" / "event_help.json"
ICON_ICNS = PKG / "icon.icns"

for _p in (CONFIG_YAML, CODEBOOK_JSON):
    if not _p.is_file():
        raise SystemExit(f"[spec] 缺少必需数据文件: {_p}")

datas = [
    (str(CONFIG_YAML), "config"),
    (str(CODEBOOK_JSON), os.path.join("data", "codebooks")),
]
if KNOWLEDGE_JSON.is_file():
    datas.append((str(KNOWLEDGE_JSON), os.path.join("data", "knowledge")))

hiddenimports = [
    "apmlog.app",
    "apmlog.cli",
    "apmlog.rpc",
    "apmlog.core.alerts",
    "apmlog.core.codebooks",
    "apmlog.core.events",
    "apmlog.core.mission",
    "apmlog.core.model",
    "apmlog.core.reader",
    "apmlog.core.store",
    "apmlog.core.trackdiff",
    "apmlog.link.cli_main",
    "apmlog.link.download",
    "apmlog.ui.logconfig",
    "apmlog.scan",
    "apmlog.ui.scandialog",
    "apmlog.ui.tracklegend",
    "apmlog.ui.trackdiffpanel",
    "apmlog.ui.loading",
    "apmlog.ui.motion",
    "apmlog.paramexport",
    "apmlog.link.params",
    "apmlog.link.endpoint",
    "apmlog.link.transport",
    "apmlog.link.fakes",
    "apmlog.link.audit",
    "apmlog.ui._decim",
    "apmlog.ui._font",
    "apmlog.ui._tilemath",
    "apmlog.ui._tiles",
    "apmlog.ui.linkpanel",
    "apmlog.ui.gauges",
    "apmlog.ui.presets",
    "apmlog.ui.seriesplot",
    "apmlog.ui.settings",
    "apmlog.ui.theme",
    "apmlog.ui.trackmap",
    "apmlog.ui.trackmap3d",
    "apmlog.ui.mapcolors",
    "apmlog.ui._gl_math",
    "apmlog.ui.model3d",
    "apmlog.ui._dem",
    "apmlog.ui._export3d",
    "apmlog.ui.eventhelp",
    "apmlog.ui.modecolors",
    "apmlog.ui.overlaydialog",
    "apmlog.ui.plugindialog",
    "apmlog.ui._switch",
    "apmlog.plugins",
    "apmlog.plugins.api",
    "apmlog.plugins.manager",
    "pymavlink",
    "pymavlink.DFReader",
    "pymavlink.dfindexer",
    "pymavlink.mavexpression",
    "pymavlink.mavutil",
    "pymavlink.generator.mavcrc",
    "pymavlink.generator.mavparse",
    "pymavlink.dialects",
    "pymavlink.dialects.v10",
    "pymavlink.dialects.v10.all",
    "pymavlink.dialects.v20",
    "pymavlink.dialects.v20.ardupilotmega",
    "serial",
    "serial.serialutil",
    "serial.serialposix",
    "serial.tools",
    "serial.tools.list_ports",
    "yaml",
    "yaml.safe_loader",
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
    "PySide6.QtNetwork",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "pyqtgraph",
    "pyqtgraph.Qt",
    "pyqtgraph.graphicsItems.PlotItem.plotConfigTemplate_generic",
    "pyqtgraph.graphicsItems.ViewBox.axisCtrlTemplate_generic",
    "pyqtgraph.GraphicsScene.exportDialogTemplate_generic",
    "pyqtgraph.multiprocess.bootstrap",
    "pyqtgraph.exporters",
]

excludes = [
    "matplotlib", "scipy", "pandas", "numba", "IPython", "pytest", "setuptools",
    "PIL", "tkinter", "unittest", "pydoc_data", "duckdb",
    "PyQt5", "PyQt6", "PySide2",
    "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineCore", "PySide6.QtWebChannel",
    "PySide6.QtWebSockets", "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtQuick3D",
    "PySide6.QtQuickControls2", "PySide6.QtQuickWidgets", "PySide6.QtPdf",
    "PySide6.QtPdfWidgets", "PySide6.QtGraphs", "PySide6.QtCharts",
    "PySide6.QtDataVisualization", "PySide6.Qt3DCore", "PySide6.Qt3DRender",
    "PySide6.Qt3DInput", "PySide6.Qt3DLogic", "PySide6.Qt3DExtras",
    "PySide6.QtBluetooth", "PySide6.QtNfc", "PySide6.QtPositioning",
    "PySide6.QtLocation", "PySide6.QtSensors", "PySide6.QtSerialBus",
    "PySide6.QtSerialPort", "PySide6.QtRemoteObjects", "PySide6.QtScxml",
    "PySide6.QtStateMachine", "PySide6.QtTextToSpeech", "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets", "PySide6.QtSpatialAudio", "PySide6.QtHelp",
    "PySide6.QtUiTools", "PySide6.QtDesigner", "PySide6.QtSql", "PySide6.QtTest",
    "PySide6.QtConcurrent", "PySide6.QtDBus", "PySide6.QtNetworkAuth",
    "PySide6.QtHttpServer",
]

a = Analysis(
    [str(ROOT / "run_gui.py")],
    pathex=[str(ROOT)],
    binaries=None,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[str(PKG / "runtime_hooks" / "apmlog_paths.py")],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    strip=False,
    upx=False,
    console=False,
    argv_emulation=False,
    icon=str(ICON_ICNS) if ICON_ICNS.is_file() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name=APP_NAME,
)

app = BUNDLE(
    coll,
    name=f"{APP_NAME}.app",
    icon=str(ICON_ICNS) if ICON_ICNS.is_file() else None,
    bundle_identifier="com.apmlogviewer.app",
    info_plist={
        "CFBundleName": APP_NAME,
        "CFBundleDisplayName": APP_NAME,
        "CFBundleShortVersionString": APP_VERSION,
        "CFBundleVersion": APP_VERSION,
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "12.0",
        "CFBundleDocumentTypes": [
            {
                "CFBundleTypeName": "ArduPilot DataFlash Log",
                "CFBundleTypeExtensions": ["bin", "BIN"],
                "CFBundleTypeRole": "Viewer",
            }
        ],
    },
)
