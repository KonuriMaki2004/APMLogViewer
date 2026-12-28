# -*- coding: utf-8 -*-
"""trackmap3d —— 轨迹地图的 3D 局部 ENU 视图（QOpenGLWidget，OpenGL 3.3 Core）。

设计要点
--------
* **坐标**：局部 ENU（X=东、Y=北、Z=上），单位米；直接复用 ``TrackResult.e/n/u``，
  不再重算投影。多条轨迹因此天然按真实高度分层，视觉 Z 轴漂移一眼能看出来。
* **地面**：无 GPS（local）画自适应米制网格；有 GPS（geodetic，≤5 km）用
  ``TileStore`` 拼接包围盒影像贴到 8×8 地面上。瓦片回调仍在 GUI 线程。
* **零外部资产**：机型网格由 :mod:`model3d` 程序化生成。
* **降级**：``initializeGL`` / ``paintGL`` 全程 try/except；``offscreen`` 或驱动缺失时
  ``isValid()`` 为 False，发 ``failed`` 信号，由 ``TrackMapWidget`` 切回 2D 并说明原因。
* **可测**：几何、相机、投影、拾取全部走 ``_gl_math`` 纯函数；GL 上传层只做搬运。

注意：``PySide6.QtOpenGL`` **不导出 GL_* 常量**（实测 6.12），所以本模块自带
``GL`` 常量表（标准 OpenGL 枚举值），集中一处便于核对。
"""
from __future__ import annotations

import logging
import math
import os
import contextlib
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence

import numpy as np
from PySide6 import QtCore, QtGui, QtOpenGL, QtOpenGLWidgets, QtWidgets

from . import _gl_math as gm
from . import _tilemath as tm
from . import _dem as dem
from . import model3d as m3
from ._tiles import (BUILTIN_SOURCES, DEFAULT_SOURCE, TileSource, TileStore,
                     default_cache_dir)
from .mapcolors import SEV_COLORS, ramp_color
from . import modecolors as mcol
from .motion import Camera3DFly
from .tracklegend import TRACK_COLORS

log = logging.getLogger(__name__)

MODE_GEODETIC = "geodetic"
MODE_LOCAL = "local"
MODE_EMPTY = "empty"

#: 3D 视图可用的设置项及默认值（与 settings.DEFAULTS 的 map3d_* 一一对应）
DEFAULT_OPTIONS: dict[str, Any] = {
    "map3d_model": "auto",
    "map3d_model_scale": 1.0,
    "map3d_color": "track",
    "map3d_camera": "orbit",
    "map3d_drop_lines": True,
    "map3d_body_axes": True,
    "map3d_speed_vector": False,
    "map3d_terrain": False,
    "map3d_terrain_anchor": True,
    "map3d_terrain_exag": 1.0,
    "map3d_z_offset": 0.0,
    "map3d_dem_url": "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png",
    "map3d_rfnd_profile": True,
    "map3d_model_size_mode": "fixed_px",   # real / boost / fixed_px
    "map3d_drop_spacing_m": 8.0,           # 垂线按米距抽稀
    "map3d_curtain": False,                # 半透明高度帘幕
    "map3d_trail_mode": False,             # 彗尾回放
    "map3d_trail_sec": 15.0,               # 彗尾长度（秒）
    "map3d_show_waypoints": True,          # 规划航线 / Home
}

CAMERA_MODES = ("orbit", "follow", "chase")
COLOR_MODES = ("track", "alt", "speed", "mode", "climb", "vibe", "batt")

#: 标准 OpenGL 枚举（QtOpenGL 未导出）
class GL:
    POINTS = 0x0000
    LINES = 0x0001
    LINE_STRIP = 0x0003
    TRIANGLES = 0x0004
    TRIANGLE_STRIP = 0x0005
    DEPTH_BUFFER_BIT = 0x0100
    COLOR_BUFFER_BIT = 0x4000
    DEPTH_TEST = 0x0B71
    BLEND = 0x0BE2
    SRC_ALPHA = 0x0302
    ONE_MINUS_SRC_ALPHA = 0x0303
    FLOAT = 0x1406
    LEQUAL = 0x0203
    MULTISAMPLE = 0x809D
    PROGRAM_POINT_SIZE = 0x8642
    TEXTURE0 = 0x84C0
    ELEMENT_ARRAY_BUFFER = 0x8893
    UNSIGNED_INT = 0x1405
    POLYGON_OFFSET_FILL = 0x8037


_VERT_COLOR = """
#version 330 core
layout(location = 0) in vec3 a_pos;
layout(location = 1) in vec4 a_col;
layout(location = 2) in float a_t;
uniform mat4 u_mvp;
uniform float u_point;
uniform float u_t_now;
uniform int u_clip_mode;      // 0=全部 1=仅已飞过 2=彗尾
uniform float u_trail_sec;
uniform float u_past_alpha;
uniform float u_sel_start;
uniform float u_sel_end;
out vec4 v_col;
void main() {
    gl_Position = u_mvp * vec4(a_pos, 1.0);
    gl_PointSize = u_point;
    float a = 1.0;
    if (u_clip_mode == 1 && a_t > u_t_now + 0.001) a = 0.0;
    else if (u_clip_mode == 2) {
        float age = u_t_now - a_t;
        if (age < 0.0) a = 0.0;
        else if (age > u_trail_sec) a = u_past_alpha;
    }
    if (u_sel_start <= u_sel_end && (a_t < u_sel_start || a_t > u_sel_end)) a *= 0.28;
    v_col = vec4(a_col.rgb, a_col.a * a);
}
"""

_FRAG_COLOR = """
#version 330 core
in vec4 v_col;
out vec4 frag;
void main() {
    if (v_col.a <= 0.002) discard;
    frag = v_col;
}
"""

_VERT_TEX = """
#version 330 core
layout(location = 0) in vec3 a_pos;
layout(location = 1) in vec2 a_uv;
uniform mat4 u_mvp;
out vec2 v_uv;
void main() {
    gl_Position = u_mvp * vec4(a_pos, 1.0);
    v_uv = a_uv;
}
"""

_FRAG_TEX = """
#version 330 core
in vec2 v_uv;
uniform sampler2D u_tex;
uniform vec4 u_tint;
uniform vec4 u_bg;
uniform float u_edge;
out vec4 frag;
void main() {
    vec4 c = texture(u_tex, v_uv) * u_tint;
    float d = min(min(v_uv.x, 1.0 - v_uv.x), min(v_uv.y, 1.0 - v_uv.y));
    float k = smoothstep(0.0, max(0.0001, u_edge), d);
    if (u_bg.a < 0.01) {
        float a = c.a * k;
        if (a <= 0.005) discard;
        frag = vec4(c.rgb, a);
    } else {
        frag = vec4(mix(u_bg.rgb, c.rgb, k), mix(u_bg.a, c.a, k));
    }
}
"""

_VERT_SKY = """
#version 330 core
out float v_y;
void main() {
    vec2 p = vec2((gl_VertexID == 1) ? 3.0 : -1.0,
                  (gl_VertexID == 2) ? 3.0 : -1.0);
    gl_Position = vec4(p, 0.9999, 1.0);
    v_y = p.y;
}
"""

_FRAG_SKY = """
#version 330 core
in float v_y;
uniform vec4 u_top;
uniform vec4 u_bottom;
out vec4 frag;
void main() {
    float t = clamp(v_y * 0.5 + 0.5, 0.0, 1.0);
    frag = mix(u_bottom, u_top, t);
}
"""


# --------------------------------------------------------------------------- #
# 数据容器
# --------------------------------------------------------------------------- #


def _qcolor_rgba(name: str | QtGui.QColor, alpha: float = 1.0) -> tuple[float, float, float, float]:
    c = name if isinstance(name, QtGui.QColor) else QtGui.QColor(str(name))
    if not c.isValid():
        c = QtGui.QColor("#00e5ff")
    return (c.redF(), c.greenF(), c.blueF(), max(0.0, min(1.0, float(alpha))))


@dataclass
class _Track3D:
    key: str
    label: str
    color: QtGui.QColor
    primary: bool
    visible: bool = True
    t: np.ndarray = field(default_factory=lambda: np.empty(0))
    e: np.ndarray = field(default_factory=lambda: np.empty(0))
    n: np.ndarray = field(default_factory=lambda: np.empty(0))
    u: np.ndarray = field(default_factory=lambda: np.empty(0))
    speed: np.ndarray = field(default_factory=lambda: np.empty(0))
    lat: np.ndarray = field(default_factory=lambda: np.empty(0))
    lon: np.ndarray = field(default_factory=lambda: np.empty(0))
    climb: np.ndarray = field(default_factory=lambda: np.empty(0))
    vibe: np.ndarray = field(default_factory=lambda: np.empty(0))
    volt: np.ndarray = field(default_factory=lambda: np.empty(0))
    mode_name: list[str] = field(default_factory=list)

    def __len__(self) -> int:
        return int(self.t.size)

    def interp(self, t: float) -> Optional[np.ndarray]:
        """按时间线性插值到 ENU 点；越界取端点，全空返回 None。"""
        if self.t.size == 0 or not math.isfinite(t):
            return None
        if self.t.size == 1:
            return np.array([self.e[0], self.n[0], self.u[0]], dtype=np.float64)
        i = int(np.searchsorted(self.t, t))
        i = max(0, min(i, self.t.size - 1))
        if i == 0:
            j, f = 0, 0.0
        else:
            j = i - 1
            dt = float(self.t[i] - self.t[j])
            f = 0.0 if abs(dt) < 1e-9 else max(0.0, min(1.0, (float(t) - float(self.t[j])) / dt))
        p0 = np.array([self.e[j], self.n[j], self.u[j]], dtype=np.float64)
        p1 = np.array([self.e[i], self.n[i], self.u[i]], dtype=np.float64)
        return p0 + (p1 - p0) * f


@dataclass
class _GroundMeta:
    z: int
    x0: int
    y0: int
    cols: int
    rows: int
    px0: float
    px1: float
    py0: float
    py1: float
    datum: str

    def key(self) -> tuple:
        return (self.z, self.x0, self.y0, self.cols, self.rows,
                round(self.px0, 2), round(self.px1, 2), round(self.py0, 2), round(self.py1, 2))


# --------------------------------------------------------------------------- #
# GL 批次
# --------------------------------------------------------------------------- #


class _Batch:
    """一个 VAO/VBO（可选 IBO）批次。上传失败只记日志，绝不向调用方抛。"""

    has_color = True

    def __init__(self, fn: "QtOpenGL.QOpenGLFunctions_3_3_Core",
                 prog: "QtOpenGL.QOpenGLShaderProgram", mode: int = GL.TRIANGLES,
                 stride: int = 7, has_t: bool = False,
                 indexed: bool = False) -> None:
        self._fn = fn
        self._prog = prog
        self.mode = mode
        self.stride = stride
        self.has_t = bool(has_t)
        self.indexed = bool(indexed)
        self.count = 0
        self.index_count = 0
        self._vao = QtOpenGL.QOpenGLVertexArrayObject()
        self._vbo = QtOpenGL.QOpenGLBuffer(QtOpenGL.QOpenGLBuffer.Type.VertexBuffer)
        self._ibo: Optional[QtOpenGL.QOpenGLBuffer] = None
        try:
            self._vao.create()
            self._vbo.create()
            if self.indexed:
                self._ibo = QtOpenGL.QOpenGLBuffer(
                    QtOpenGL.QOpenGLBuffer.Type.IndexBuffer)
                self._ibo.create()
        except Exception as exc:                       # pragma: no cover - 驱动差异
            log.debug("3D 批次创建失败: %s", exc)

    def _bind_attrs(self) -> None:
        self._prog.bind()
        self._prog.enableAttributeArray(0)
        self._prog.setAttributeBuffer(0, GL.FLOAT, 0, 3, self.stride * 4)
        if self.has_color:
            self._prog.enableAttributeArray(1)
            self._prog.setAttributeBuffer(1, GL.FLOAT, 3 * 4, 4, self.stride * 4)
        else:
            self._prog.enableAttributeArray(1)
            self._prog.setAttributeBuffer(1, GL.FLOAT, 3 * 4, 2, self.stride * 4)
        if self.has_t:
            self._prog.enableAttributeArray(2)
            self._prog.setAttributeBuffer(2, GL.FLOAT, 7 * 4, 1, self.stride * 4)
        self._prog.release()

    def upload(self, arr: Optional[np.ndarray], mode: Optional[int] = None,
               t: Optional[np.ndarray] = None) -> None:
        if mode is not None:
            self.mode = int(mode)
        if arr is None or not isinstance(arr, np.ndarray) or arr.size == 0:
            self.count = 0
            self.index_count = 0
            if mode is not None:
                self.mode = int(mode)
            return
        try:
            data_arr = arr
            if t is not None:
                tt = np.asarray(t, dtype=np.float64).reshape(-1, 1)
                if tt.shape[0] != arr.shape[0]:
                    tt = np.resize(tt, (arr.shape[0], 1))
                data_arr = np.concatenate([arr, tt], axis=1)
                self.stride = 8
                self.has_t = True
            data = np.ascontiguousarray(data_arr, dtype=np.float32)
            self.count = int(data.shape[0])
            self.index_count = 0
            self._vao.bind()
            self._vbo.bind()
            self._vbo.allocate(data.tobytes(), int(data.nbytes))
            self._bind_attrs()
            self._vbo.release()
            self._vao.release()
        except Exception as exc:                       # pragma: no cover - 驱动差异
            self.count = 0
            log.debug("3D 批次上传失败: %s", exc)

    def upload_indexed(self, vertices: np.ndarray, indices: np.ndarray,
                       mode: Optional[int] = None) -> None:
        """带 32 位索引的网格；地面 n>=64 时顶点数可超 65535。"""
        if mode is not None:
            self.mode = int(mode)
        if self._ibo is None:
            self.upload(vertices, mode)
            return
        if vertices is None or vertices.size == 0 or indices is None or indices.size == 0:
            self.count = self.index_count = 0
            return
        try:
            v = np.ascontiguousarray(vertices, dtype=np.float32)
            idx = np.ascontiguousarray(indices, dtype=np.uint32)
            self.count = int(v.shape[0])
            self.index_count = int(idx.size)
            self._vao.bind()
            self._vbo.bind()
            self._vbo.allocate(v.tobytes(), int(v.nbytes))
            self._bind_attrs()
            self._ibo.bind()
            self._ibo.allocate(idx.tobytes(), int(idx.nbytes))
            self._vao.release()
            self._ibo.release()
            self._vbo.release()
        except Exception as exc:                       # pragma: no cover
            self.count = self.index_count = 0
            log.debug("3D 索引批次上传失败: %s", exc)

    def draw(self) -> None:
        if self.count <= 0:
            return
        try:
            self._vao.bind()
            if self.index_count > 0:
                self._fn.glDrawElements(int(self.mode), int(self.index_count),
                                        GL.UNSIGNED_INT, 0)
            else:
                self._fn.glDrawArrays(int(self.mode), 0, int(self.count))
            self._vao.release()
        except Exception as exc:                       # pragma: no cover
            log.debug("3D 批次绘制失败: %s", exc)

    def destroy(self) -> None:
        self.count = self.index_count = 0
        objs = [self._vbo, self._vao]
        if self._ibo is not None:
            objs.append(self._ibo)
        for obj in objs:
            try:
                obj.destroy()
            except Exception:                          # pragma: no cover
                pass


class _TexBatch(_Batch):
    has_color = False


def _arr(pts: np.ndarray, colors: np.ndarray, stride: int = 7) -> np.ndarray:
    """拼 (N,3) + (N,4) 或 (N,2) 的交错数组。"""
    p = np.asarray(pts, dtype=np.float64).reshape(-1, 3)
    c = np.asarray(colors, dtype=np.float64)
    if c.ndim == 1:
        c = np.tile(c.reshape(1, -1), (p.shape[0], 1))
    if c.shape[0] != p.shape[0]:
        c = np.resize(c, (p.shape[0], c.shape[1]))
    if stride == 7 and c.shape[1] == 3:
        c = np.concatenate([c, np.ones((c.shape[0], 1))], axis=1)
    return np.concatenate([p, c], axis=1)


def _segments(points: np.ndarray) -> np.ndarray:
    """(N,3) 折线 → (N-1,2,3) 线段。"""
    a = np.asarray(points, dtype=np.float64).reshape(-1, 3)
    if a.shape[0] < 2:
        return np.empty((0, 2, 3), dtype=np.float64)
    return np.stack([a[:-1], a[1:]], axis=1)


def penetration_mask(u, ground, threshold: float = 2.0) -> np.ndarray:
    """低于地形超过 ``threshold`` 米的点（与 shader 无关的纯逻辑，便于单测）。"""
    a = np.asarray(u, dtype=np.float64)
    b = np.asarray(ground, dtype=np.float64)
    n = min(a.size, b.size)
    return np.isfinite(a[:n]) & np.isfinite(b[:n]) & (a[:n] < b[:n] - float(threshold))


def clip_alpha(t, t_now: float, mode: int, trail_sec: float = 15.0,
               past_alpha: float = 0.25,
               sel: tuple[float, float] = (float("nan"), float("nan"))) -> float:
    """着色器片元 alpha 的 Python 镜像（测试/说明用，保证与 GLSL 语义一致）。"""
    a = 1.0
    tt = float(t)
    if int(mode) == 1 and tt > float(t_now) + 0.001:
        a = 0.0
    elif int(mode) == 2:
        age = float(t_now) - tt
        if age < 0.0:
            a = 0.0
        elif age > float(trail_sec):
            a = float(past_alpha)
    s0, s1 = sel
    if math.isfinite(s0) and math.isfinite(s1) and (tt < s0 or tt > s1):
        a *= 0.28
    return a


# --------------------------------------------------------------------------- #
# HUD（普通子控件 + QPainter，不依赖 GL 字体）
# --------------------------------------------------------------------------- #


class _Hud(QtWidgets.QWidget):
    """左上信息 / 左下比例尺 / 右下操作提示。全部半透明胶囊，不抢鼠标。"""

    def __init__(self, parent: QtWidgets.QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self._lines: list[str] = []
        self._scale = ""
        self._hint = "左键旋转 · 右键平移 · 滚轮缩放 · F 适配"
        self._mpp = float("nan")
        self._color_title = ""
        self._color_min = float("nan")
        self._color_max = float("nan")
        self._legend: list[tuple[str, str]] = []
        self._yaw = 0.0
        self._pitch = 25.0
        self._collapsed = False
        self._warning = ""
        self._wp_labels: list[tuple[float, float, int]] = []

    def set_collapsed(self, on: bool) -> None:
        self._collapsed = bool(on)
        self.update()

    def set_info(self, lines: Sequence[str], scale_text: str = "",
                 mpp: float = float("nan"), hint: str = "",
                 color_title: str = "", color_min: float = float("nan"),
                 color_max: float = float("nan"),
                 legend: Optional[Sequence[tuple[str, str]]] = None,
                 yaw: float = 0.0, pitch: float = 25.0,
                 warning: str = "",
                 waypoint_labels: Optional[Sequence[tuple[float, float, int]]] = None) -> None:
        self._lines = [str(x) for x in lines if str(x)]
        self._scale = str(scale_text)
        self._mpp = float(mpp)
        self._color_title = str(color_title)
        self._color_min = float(color_min)
        self._color_max = float(color_max)
        self._legend = [(str(a), str(b)) for a, b in (legend or ())]
        self._yaw = float(yaw)
        self._pitch = float(pitch)
        self._warning = str(warning)
        self._wp_labels = [(float(a), float(b), int(c))
                           for a, b, c in (waypoint_labels or ())]
        if hint:
            self._hint = str(hint)
        self.update()

    def paintEvent(self, ev: QtGui.QPaintEvent) -> None:      # noqa: N802
        p = QtGui.QPainter(self)
        try:
            p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
            f = QtGui.QFont(self.font())
            f.setPointSizeF(max(8.0, f.pointSizeF()))
            p.setFont(f)
            fm = QtGui.QFontMetrics(f)
            pad = 7
            lh = fm.height() + 2
            if self._lines:
                lines = self._lines[:1] if self._collapsed else self._lines
                wmax = max(fm.horizontalAdvance(s) for s in lines)
                box = QtCore.QRectF(10, 8, wmax + pad * 2 + 22,
                                   lh * len(lines) + pad * 2 - 4)
                self._info_box = box
                p.setPen(QtCore.Qt.PenStyle.NoPen)
                p.setBrush(QtGui.QColor(12, 16, 20, 185))
                p.drawRoundedRect(box, 6, 6)
                p.setPen(QtGui.QColor("#e8eef2"))
                for i, s in enumerate(lines):
                    p.drawText(QtCore.QRectF(box.left() + pad, box.top() + pad - 2 + i * lh,
                                             box.width() - pad * 2 - 18, lh),
                               QtCore.Qt.AlignmentFlag.AlignLeft
                               | QtCore.Qt.AlignmentFlag.AlignVCenter, s)
            else:
                self._info_box = QtCore.QRectF(10, 8, 120, 24)

            if self._color_title or self._legend:
                self._paint_legend(p, fm)
            self._paint_compass(p, fm)
            for wx, wy, seq in self._wp_labels:
                p.setPen(QtGui.QPen(QtGui.QColor(20, 24, 28, 220), 1.0))
                p.setBrush(QtGui.QColor("#ffd166"))
                p.drawEllipse(QtCore.QPointF(wx, wy), 8.0, 8.0)
                p.setPen(QtGui.QColor("#20242a"))
                p.setFont(QtGui.QFont(self.font().family(), 7, QtGui.QFont.Weight.Bold))
                p.drawText(QtCore.QRectF(wx - 8, wy - 8, 16, 16),
                           QtCore.Qt.AlignmentFlag.AlignCenter, str(seq))
                p.setFont(f)

            # 左下比例尺
            if math.isfinite(self._mpp) and self._mpp > 0:
                step_m, step_px = tm.nice_scale_step(self._mpp, 96.0)
                if math.isfinite(step_px) and step_px >= 8:
                    x0 = 16
                    y0 = self.height() - 40
                    p.setPen(QtCore.Qt.PenStyle.NoPen)
                    p.setBrush(QtGui.QColor(12, 16, 20, 175))
                    p.drawRoundedRect(QtCore.QRectF(x0 - 8, y0 - 26, step_px + 120, 34), 5, 5)
                    p.setPen(QtGui.QPen(QtGui.QColor("#eef3f6"), 2.0))
                    p.drawLine(QtCore.QPointF(x0, y0), QtCore.QPointF(x0 + step_px, y0))
                    p.drawLine(QtCore.QPointF(x0, y0 - 5), QtCore.QPointF(x0, y0 + 5))
                    p.drawLine(QtCore.QPointF(x0 + step_px, y0 - 5),
                               QtCore.QPointF(x0 + step_px, y0 + 5))
                    txt = f"{step_m:,.0f} m" if step_m >= 1 else f"{step_m * 1000:.0f} cm"
                    p.setPen(QtGui.QColor("#e8eef2"))
                    p.drawText(QtCore.QRectF(x0 - 4, y0 - 24, step_px + 118, 17),
                               QtCore.Qt.AlignmentFlag.AlignLeft
                               | QtCore.Qt.AlignmentFlag.AlignVCenter, txt + "（中心处）")

            if self._warning:
                tw = fm.horizontalAdvance(self._warning)
                box = QtCore.QRectF((self.width() - tw) / 2 - 10, self.height() - 70,
                                   tw + 20, 24)
                p.setPen(QtCore.Qt.PenStyle.NoPen)
                p.setBrush(QtGui.QColor(120, 72, 12, 210))
                p.drawRoundedRect(box, 5, 5)
                p.setPen(QtGui.QColor("#ffe6b0"))
                p.drawText(box, QtCore.Qt.AlignmentFlag.AlignCenter, self._warning)

            # 右下操作提示
            if self._hint:
                tw = fm.horizontalAdvance(self._hint)
                box = QtCore.QRectF(self.width() - tw - 24, self.height() - 38, tw + 18, 24)
                p.setPen(QtCore.Qt.PenStyle.NoPen)
                p.setBrush(QtGui.QColor(12, 16, 20, 150))
                p.drawRoundedRect(box, 5, 5)
                p.setPen(QtGui.QColor("#c9d4db"))
                p.drawText(box, QtCore.Qt.AlignmentFlag.AlignCenter, self._hint)
        except Exception:                                  # noqa: BLE001 HUD 不能拖垮视图
            log.debug("3D HUD 绘制失败", exc_info=True)
        finally:
            p.end()

    def _legend_height(self) -> int:
        has_ramp = math.isfinite(self._color_min) and math.isfinite(self._color_max)
        return (56 if has_ramp else 28) + 17 * len(self._legend) + 8

    def _paint_legend(self, p: QtGui.QPainter, fm: QtGui.QFontMetrics) -> None:
        """右上角色条 + 线型图例；不遮左上信息块。"""
        has_ramp = math.isfinite(self._color_min) and math.isfinite(self._color_max)
        x = self.width() - 176
        y = 10
        h = self._legend_height()
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor(12, 16, 20, 185))
        p.drawRoundedRect(QtCore.QRectF(x, y, 166, h), 6, 6)
        p.setPen(QtGui.QColor("#e8eef2"))
        p.drawText(QtCore.QRectF(x + 8, y + 4, 150, 18),
                   QtCore.Qt.AlignmentFlag.AlignLeft, self._color_title or "图例")
        if has_ramp:
            bar = QtCore.QRectF(x + 8, y + 25, 150, 9)
            grad = QtGui.QLinearGradient(bar.topLeft(), bar.topRight())
            for k in (0.0, 0.25, 0.5, 0.75, 1.0):
                grad.setColorAt(k, ramp_color(k))
            p.setBrush(QtGui.QBrush(grad))
            p.setPen(QtGui.QPen(QtGui.QColor(255, 255, 255, 70), 1.0))
            p.drawRect(bar)
            p.setPen(QtGui.QColor("#c9d4db"))
            p.drawText(QtCore.QRectF(x + 8, y + 36, 150, 14),
                       QtCore.Qt.AlignmentFlag.AlignLeft, f"{self._color_min:,.1f}")
            p.drawText(QtCore.QRectF(x + 8, y + 36, 150, 14),
                       QtCore.Qt.AlignmentFlag.AlignRight, f"{self._color_max:,.1f}")
            yy = y + 54
        else:
            yy = y + 26
        for name, col in self._legend:
            c = QtGui.QColor(col)
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(c if c.isValid() else QtGui.QColor("#00e5ff"))
            p.drawRect(QtCore.QRectF(x + 9, yy + 3, 9, 9))
            p.setPen(QtGui.QColor("#c9d4db"))
            p.drawText(QtCore.QRectF(x + 24, yy - 1, 134, 16),
                       QtCore.Qt.AlignmentFlag.AlignLeft, name)
            yy += 16

    def _paint_compass(self, p: QtGui.QPainter, fm: QtGui.QFontMetrics) -> None:
        """3D 指北针：跟随相机实际注视方位，红针 N 始终指向屏幕上的真实正北。"""
        cx = self.width() - 42
        cy = 10 + (self._legend_height() if (self._color_title or self._legend) else 0) + 40
        r = 22
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor(12, 16, 20, 170))
        p.drawEllipse(QtCore.QPointF(cx, cy), r + 3, r + 3)
        p.setPen(QtGui.QPen(QtGui.QColor(255, 255, 255, 55), 1.0))
        p.drawEllipse(QtCore.QPointF(cx, cy), r, r)
        view_hdg = gm.camera_view_heading(self._yaw, self._pitch)
        ang = math.radians(-view_hdg)
        sn, cs = math.sin(ang), math.cos(ang)
        nx = cx + r * 0.80 * sn
        ny = cy - r * 0.80 * cs
        sx = cx - r * 0.52 * sn
        sy = cy + r * 0.52 * cs
        p.setPen(QtGui.QPen(QtGui.QColor(180, 195, 206, 140), 1.6))
        p.drawLine(QtCore.QPointF(cx, cy), QtCore.QPointF(sx, sy))
        p.setPen(QtGui.QPen(QtGui.QColor("#ff5a4f"), 2.2))
        p.drawLine(QtCore.QPointF(cx, cy), QtCore.QPointF(nx, ny))
        p.setBrush(QtGui.QColor("#ff5a4f"))
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.drawEllipse(QtCore.QPointF(nx, ny), 3.0, 3.0)
        lx = cx + (r + 8) * sn
        ly = cy - (r + 8) * cs
        p.setPen(QtGui.QColor("#e8eef2"))
        p.drawText(QtCore.QRectF(lx - 8, ly - 7, 16, 14),
                   QtCore.Qt.AlignmentFlag.AlignCenter, "N")
        hdg_disp = int(round(view_hdg)) % 360
        cap = f"视角 {hdg_disp}° · 俯角 {self._pitch:.0f}°"
        cw = fm.horizontalAdvance(cap) + 14
        cap_rect = QtCore.QRectF(self.width() - cw - 10, cy + r + 15, cw, 18)
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor(12, 16, 20, 175))
        p.drawRoundedRect(cap_rect, 4, 4)
        p.setPen(QtGui.QColor("#e8eef2"))
        p.drawText(cap_rect, QtCore.Qt.AlignmentFlag.AlignCenter, cap)


# --------------------------------------------------------------------------- #
# 主视图
# --------------------------------------------------------------------------- #


class TrackMap3DView(QtOpenGLWidgets.QOpenGLWidget):
    """轨迹地图的 3D 画布。对外的数据入口与 ``TrackMapWidget`` 一一对应。"""

    timeChanged = QtCore.Signal(float)
    failed = QtCore.Signal(str)
    modelChanged = QtCore.Signal(str)
    cameraChanged = QtCore.Signal(str)
    optionChanged = QtCore.Signal(str, object)

    MAX_POINTS = 4000
    CLICK_RADIUS_PX = 14.0
    MAX_GROUND_TILES = 48
    MAX_FAR_GROUND_TILES = 49
    FAR_TERRAIN_MIN_HALF_M = 3500.0
    FAR_TERRAIN_MAX_HALF_M = 35000.0

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None,
                 tiles: Optional[TileStore] = None,
                 cache_dir: Optional[str] = None,
                 source: Optional[TileSource] = None) -> None:
        super().__init__(parent)
        fmt = QtGui.QSurfaceFormat()
        fmt.setVersion(3, 3)
        fmt.setProfile(QtGui.QSurfaceFormat.OpenGLContextProfile.CoreProfile)
        fmt.setDepthBufferSize(24)
        fmt.setSamples(4)
        if os.environ.get("APMLOG_GL_DEBUG", "").strip() in ("1", "true", "yes"):
            fmt.setOption(QtGui.QSurfaceFormat.FormatOption.DebugContext)
        self.setFormat(fmt)
        self.setMinimumSize(320, 240)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)

        # ---- 数据 ----
        self._mode = MODE_EMPTY
        self._entries: list[dict[str, Any]] = []
        self._tracks: list[_Track3D] = []
        self._origin: tuple[float, float] = (float("nan"), float("nan"))
        self._params: dict[str, Any] = {}
        self._events: list[dict[str, Any]] = []
        self._event_pos = np.empty((0, 3))
        self._event_col = np.empty((0, 4))
        self._event_t = np.empty(0)
        self._att_t = np.empty(0)
        self._att_pitch = np.empty(0)
        self._att_roll = np.empty(0)
        self._att_yaw = np.empty(0)
        self._alt_t = np.empty(0)
        self._alt_v = np.empty(0)
        self._time = float("nan")
        self._playhead = float("inf")
        self._follow_time = False
        self._play_follow = False
        self._visible: Optional[set[str]] = None

        # ---- 选项 / 模型 ----
        self._opts: dict[str, Any] = dict(DEFAULT_OPTIONS)
        self._load_settings()
        self._guess: m3.ModelGuess = m3.detect_model({})
        self._model_id = self._guess.model_id
        self._model_auto = True
        self._model_basis = self._guess.basis

        # ---- 相机 ----
        self._cam = gm.OrbitCamera()
        self._drag_mode = 0                 # 1=旋转 2=平移
        self._drag_last = QtCore.QPoint()
        self._drag_moved = 0
        self._drag_button = QtCore.Qt.MouseButton.NoButton

        # ---- GL ----
        self._gl_ok = False
        self._gl_reason = ""
        self._failed_once = False
        self._checked_gl = False
        self._in_gl = False
        self._fn: Optional[QtOpenGL.QOpenGLFunctions_3_3_Core] = None
        self._prog_color: Optional[QtOpenGL.QOpenGLShaderProgram] = None
        self._prog_tex: Optional[QtOpenGL.QOpenGLShaderProgram] = None
        self._u_col_mvp: int = -1
        self._u_col_point: int = -1
        self._u_tex_mvp: int = -1
        self._u_tex_tex: int = -1
        self._u_tex_tint: int = -1
        self._u_col_clip: int = -1
        self._u_col_tnow: int = -1
        self._u_col_trail: int = -1
        self._u_col_past: int = -1
        self._u_col_sel0: int = -1
        self._u_col_sel1: int = -1
        self._u_tex_bg: int = -1
        self._u_tex_edge: int = -1
        self._u_sky_top: int = -1
        self._u_sky_bottom: int = -1
        self._batches: list[_Batch] = []
        self._b_ground: Optional[_TexBatch] = None
        self._b_ground_far: Optional[_TexBatch] = None
        self._b_grid: Optional[_Batch] = None
        self._b_proj: Optional[_Batch] = None
        self._b_tracks: list[_Batch] = []
        self._b_drops: Optional[_Batch] = None
        self._b_events: Optional[_Batch] = None
        self._b_model_tris: dict[str, _Batch] = {}
        self._b_model_lines: dict[str, _Batch] = {}
        self._b_axes: Optional[_Batch] = None
        self._b_speed: Optional[_Batch] = None
        self._b_cursor: Optional[_Batch] = None
        self._tex: Optional[QtOpenGL.QOpenGLTexture] = None
        self._ground_image: Optional[QtGui.QImage] = None
        self._ground_meta: Optional[_GroundMeta] = None
        self._ground_key: tuple = ()
        self._ground_requested: set[tuple] = set()
        self._tex_dirty = False
        self._tex_far: Optional[QtOpenGL.QOpenGLTexture] = None
        self._ground_far_image: Optional[QtGui.QImage] = None
        self._ground_far_meta: Optional[_GroundMeta] = None
        self._ground_far_key: tuple = ()
        self._tex_far_dirty = False
        self._ground_radius_m: float = 0.0

        # ---- DEM 真实地形 ----
        self._dem_meta: Optional[dem.DemCoverage] = None
        self._dem_h: Optional[np.ndarray] = None
        self._dem_ref: float = 0.0
        self._dem_loaded: set[tuple[int, int]] = set()
        self._dem_requested: set[tuple[int, int]] = set()
        self._dem_failed = False
        self._dem_timer = QtCore.QTimer(self)
        self._dem_timer.setSingleShot(True)
        self._dem_timer.setInterval(12000)
        self._dem_timer.timeout.connect(self._on_dem_timeout)

        # ---- 机载测距真实地面剖面 ----
        self._radar_t = np.empty(0)
        self._radar_g = np.empty(0)
        self._radar_label = ""
        self._b_radar: Optional[_Batch] = None
        self._b_radar_ties: Optional[_Batch] = None

        # ---- P1/P2：帘幕、穿地、航点、标尺、天空 ----
        self._b_curtains: list[_Batch] = []
        self._b_penetration: Optional[_Batch] = None
        self._b_waypoints: Optional[_Batch] = None
        self._b_home: Optional[_Batch] = None
        self._b_ruler: Optional[_Batch] = None
        self._b_sky: Optional[_Batch] = None
        self._prog_sky: Optional[QtOpenGL.QOpenGLShaderProgram] = None
        self._penetration_count = 0
        self._color_range: tuple[float, float] = (float("nan"), float("nan"))
        self._color_note = ""
        self._waypoints: list[dict[str, Any]] = []
        self._selection = (float("nan"), float("nan"))
        self._mode_t = np.empty(0)
        self._mode_names: list[str] = []
        self._vibe_t = np.empty(0)
        self._vibe_v = np.empty(0)
        self._volt_t = np.empty(0)
        self._volt_v = np.empty(0)
        self._hud_collapsed = False
        self._cam_fly = Camera3DFly(self)
        self._hover_timer = QtCore.QElapsedTimer()
        self._hover_timer.start()
        self._gl_debug = os.environ.get("APMLOG_GL_DEBUG", "").strip() in ("1", "true", "yes")
        self._gl_logger = None

        # ---- 瓦片 ----
        self._owns_tiles = tiles is None
        self._tiles = tiles if tiles is not None else TileStore(
            cache_dir=cache_dir or default_cache_dir(), parent=self)
        self._src = source or next((s for s in BUILTIN_SOURCES if s.name == DEFAULT_SOURCE),
                                   BUILTIN_SOURCES[0])
        try:
            self._tiles.tile_ready.connect(self._on_tile_ready)
        except Exception:                                  # pragma: no cover
            pass

        # DEM 走独立 TileStore（自己的 z 级/并发/缓存），但目录挂在影像缓存下，
        # 这样“打开瓦片目录”能同时看到 tiles/ 与 tiles/dem/，不会写成日志目录。
        try:
            dem_cache = os.path.join(self._tiles.cache_dir, "dem")
        except Exception:                                  # noqa: BLE001
            dem_cache = None
        self._dem = dem.DemStore(cache_dir=dem_cache, parent=self)
        try:
            self._dem.set_url(str(self._opts.get("map3d_dem_url") or dem.DEFAULT_DEM_URL))
        except Exception:                                  # noqa: BLE001
            log.debug("DEM 源初始化失败，保留默认", exc_info=True)
        self._dem.tileDecoded.connect(self._on_dem_tile)
        self._dem.tileFailed.connect(self._on_dem_failed)

        # ---- 子控件 ----
        self._toolbar = self._build_toolbar()
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self._toolbar)
        lay.addStretch(1)
        self._hud = _Hud(self)
        self._hud.setGeometry(0, self._toolbar.height(), 640, 400)
        self._hud.raise_()
        self._hud_btn = QtWidgets.QToolButton(self)
        self._hud_btn.setText("▾")
        self._hud_btn.setAutoRaise(True)
        self._hud_btn.setFixedSize(18, 18)
        self._hud_btn.setToolTip("折叠/展开左上信息块")
        self._hud_btn.setStyleSheet("QToolButton{color:#c9d4db;background:rgba(12,16,20,170);}")
        self._hud_btn.clicked.connect(self._toggle_hud)
        self._hud_btn.raise_()

        # 跟随模式的高频 playhead 合并重画
        self._ph_timer = QtCore.QTimer(self)
        self._ph_timer.setSingleShot(True)
        self._ph_timer.setInterval(120)
        self._ph_timer.timeout.connect(self._on_playhead_tick)
        self._sync_toolbar()
        self._update_hud()

    # ================================================================ 选项
    def _load_settings(self) -> None:
        try:
            from .settings import settings as _st
            s = _st()
            for k in DEFAULT_OPTIONS:
                self._opts[k] = s.get(k)
        except Exception:                          # noqa: BLE001 设置不可用就用默认值
            log.debug("3D 设置读取失败，用默认值", exc_info=True)

    def options(self) -> dict[str, Any]:
        return dict(self._opts)

    def set_options(self, opts: Optional[dict[str, Any]]) -> None:
        """外部（设置页/主窗）推送选项；未知键忽略，类型不合法回默认。"""
        if not opts:
            self._sync_toolbar()
            return
        changed: list[str] = []
        for k, v in opts.items():
            if k not in DEFAULT_OPTIONS:
                continue
            fixed = self._coerce(k, v)
            if self._opts.get(k) != fixed:
                self._opts[k] = fixed
                changed.append(k)
        if not changed:
            self._sync_toolbar()
            return
        if any(k in ("map3d_model",) for k in changed):
            self._refresh_model()
        if "map3d_dem_url" in changed:
            try:
                self._dem.set_url(str(self._opts.get("map3d_dem_url") or dem.DEFAULT_DEM_URL))
            except Exception:                      # noqa: BLE001 换源失败保留旧源
                log.debug("DEM 源切换失败", exc_info=True)
            self._dem_meta = None
            self._dem_h = None
            self._dem_loaded.clear()
            self._dem_requested.clear()
            self._dem_failed = False
            self._dem_timer.stop()
        if "map3d_camera" in changed:
            self._apply_camera_to_time()
        if any(k in ("map3d_color", "map3d_drop_lines", "map3d_terrain",
                     "map3d_terrain_anchor", "map3d_terrain_exag",
                     "map3d_z_offset", "map3d_dem_url",
                     "map3d_rfnd_profile", "map3d_drop_spacing_m",
                     "map3d_curtain", "map3d_show_waypoints") for k in changed):
            self._rebuild_static()
        else:
            self.update()
        self._sync_toolbar()
        self._update_hud()

    def _coerce(self, key: str, value: Any) -> Any:
        d = DEFAULT_OPTIONS[key]
        try:
            if isinstance(d, bool):
                return bool(value)
            if isinstance(d, int):
                return int(round(float(value)))
            if isinstance(d, float):
                return float(value)
        except (TypeError, ValueError):
            return d
        if key == "map3d_model":
            s = str(value or "auto")
            return s if s == "auto" or s in m3.MODELS else "auto"
        if key == "map3d_color":
            s = str(value or "track")
            return s if s in COLOR_MODES else "track"
        if key == "map3d_camera":
            s = str(value or "orbit")
            return s if s in CAMERA_MODES else "orbit"
        if key == "map3d_model_size_mode":
            s = str(value or "fixed_px")
            return s if s in ("fixed_px", "boost", "real") else "fixed_px"
        return str(value if value is not None else d)

    def _set_option(self, key: str, value: Any) -> None:
        """工具栏改一项：本地立即生效 + 尽力落盘（主窗也会再同步一次）。"""
        self.set_options({key: value})
        self.optionChanged.emit(key, self._opts.get(key))
        try:
            from .settings import settings as _st
            _st().set(key, self._opts.get(key))
        except Exception:                          # noqa: BLE001 落盘失败不影响当前会话
            log.debug("3D 选项落盘失败: %s", key, exc_info=True)

    # ================================================================ 数据入口
    def set_scene(self, tracks: Sequence[dict[str, Any]], mode: str = MODE_LOCAL) -> None:
        """tracks: [{key,label,color,tr,primary,visible}]；只取 ENU 数据。"""
        self._entries = [dict(t) for t in (tracks or [])]
        self._mode = mode if mode in (MODE_LOCAL, MODE_GEODETIC) else MODE_EMPTY
        self._rebuild_tracks_from_entries()
        self._refresh_model()
        self._origin = self._detect_origin()
        self._ground_key = ()
        self._ground_far_key = ()
        if self._tracks:
            self.fit_view()
        self._rebuild_static()
        self._update_hud()
        self.update()

    def set_visible(self, keys: Iterable[str]) -> None:
        self._visible = {str(k) for k in (keys or [])}
        for tr in self._tracks:
            tr.visible = (tr.key in self._visible) if self._visible is not None else True
        self._rebuild_static()
        self.update()

    def set_events(self, events: Sequence[dict[str, Any]]) -> None:
        self._events = [dict(e) for e in (events or [])]
        self._rebuild_events()
        self.update()

    def set_attitude(self, t, pitch, roll, yaw) -> None:
        arr = lambda x: np.asarray(x if x is not None else [], dtype=float)   # noqa: E731
        ts, pi, ro, ya = arr(t)[:], arr(pitch), arr(roll), arr(yaw)
        n = min(ts.size, pi.size, ro.size, ya.size)
        self._att_t, self._att_pitch = ts[:n], pi[:n]
        self._att_roll, self._att_yaw = ro[:n], ya[:n]
        self._update_hud()
        self.update()

    def set_altitude(self, t, alt, source: str = "气压") -> None:
        arr = lambda x: np.asarray(x if x is not None else [], dtype=float)   # noqa: E731
        ts, vs = arr(t)[:], arr(alt)[:]
        n = min(ts.size, vs.size)
        self._alt_t, self._alt_v = ts[:n], vs[:n]
        self.update()

    def set_radar_profile(self, t, ground, label: str = "") -> None:
        """喂机载测距反推的真实地面剖面（RFND / TERR）。

        ``ground`` 是**相对起飞点**的地面高度（米）：RFND 用 ``u - dist``，
        TERR.Alt 用 ``terr_alt - home_alt``，TERR.Height 用 ``u - height``。
        水平坐标由主轨迹在对应时刻插值得到；无报文时清空即可。
        """
        arr = lambda x: np.asarray(x if x is not None else [], dtype=float)   # noqa: E731
        ts, gs = arr(t)[:], arr(ground)[:]
        n = min(ts.size, gs.size)
        self._radar_t, self._radar_g = ts[:n], gs[:n]
        self._radar_label = str(label or "")
        self._rebuild_radar()
        self._update_hud()
        self.update()

    def radar_info(self) -> dict[str, Any]:
        return {"points": int(self._radar_t.size), "label": self._radar_label,
                "enabled": bool(self._opts.get("map3d_rfnd_profile"))}

    def set_aux_series(self, *, vibe_t=None, vibe_v=None, volt_t=None, volt_v=None,
                       modes_t=None, mode_names=None) -> None:
        """喂可选标量：振动峰值 / 电池电压 / 飞行模式序列（均可缺省）。"""
        arr = lambda x: np.asarray(x if x is not None else [], dtype=float)   # noqa: E731
        if vibe_t is not None or vibe_v is not None:
            a, b = arr(vibe_t), arr(vibe_v)
            n = min(a.size, b.size)
            self._vibe_t, self._vibe_v = a[:n], b[:n]
        if volt_t is not None or volt_v is not None:
            a, b = arr(volt_t), arr(volt_v)
            n = min(a.size, b.size)
            self._volt_t, self._volt_v = a[:n], b[:n]
        if modes_t is not None or mode_names is not None:
            a = arr(modes_t)
            names = [str(x) for x in (mode_names or ())]
            n = min(a.size, len(names))
            self._mode_t, self._mode_names = a[:n], names[:n]
        self._refresh_track_series()
        self._rebuild_static()
        self.update()

    def set_waypoints(self, waypoints: Optional[Sequence[dict[str, Any]]]) -> None:
        """规划航线（CMD）航点；由 app 从 store 提取后传入。"""
        self._waypoints = [dict(w) for w in (waypoints or [])]
        self._rebuild_waypoints()
        self.update()

    def set_selection(self, t0: float, t1: float) -> None:
        """时间轴选区（用于 shader 高亮；NaN/NaN 清除）。"""
        try:
            a, b = float(t0), float(t1)
        except (TypeError, ValueError):
            a = b = float("nan")
        self._selection = (a, b) if (math.isfinite(a) and math.isfinite(b)) else (
            float("nan"), float("nan"))
        self.update()


    def set_params(self, params: Optional[dict[str, Any]]) -> None:
        """全量参数（``store.params()``），用于自动识别默认机型。"""
        self._params = dict(params or {})
        self._refresh_model()
        self._update_hud()
        self.update()

    def set_source(self, src: Optional[TileSource]) -> None:
        """跟随 2D 地图切底图：重建地面纹理（GCJ/WGS、缩放级都会变）。"""
        if src is None or getattr(src, "name", "") == self._src.name:
            return
        self._src = src
        self._ground_key = ()
        self._ground_meta = None
        self._ground_image = None
        self._ground_far_key = ()
        self._ground_far_meta = None
        self._ground_far_image = None
        self._ground_requested.clear()
        self._tex_dirty = True
        self._tex_far_dirty = True
        self._rebuild_static()
        self._update_hud()
        self.update()

    def set_track_follow(self, on: bool) -> None:
        self._follow_time = bool(on)
        self._ph_timer.stop()
        if self._follow_time and math.isfinite(float(self._time)):
            self._playhead = float(self._time)
        # 轨迹始终是单 VBO；播放/跟随只更新 shader 的 u_clip_mode，不重建。
        self.update()

    def _on_playhead_tick(self) -> None:
        self.update()

    def set_playhead(self, t: float) -> None:
        try:
            tt = float(t)
        except (TypeError, ValueError):
            return
        if not math.isfinite(tt) or tt == self._playhead:
            return
        self._playhead = tt
        if self._follow_time:
            # 播放头本身就是当前时刻：机体/游标/相机也跟到此处；轨迹仍只靠 uniform 裁剪。
            self._time = tt
            self._apply_camera_to_time()
            self._upload_dynamic()
            self._update_hud()
            self.update()

    def set_playback_follow(self, on: bool) -> None:
        self._play_follow = bool(on)

    def set_time(self, t: float) -> None:
        try:
            tt = float(t)
        except (TypeError, ValueError):
            return
        if not math.isfinite(tt):
            return
        self._time = tt
        if self._follow_time:
            self._playhead = tt      # 不重复调用 set_playhead，避免同一帧上传两次游标
        self._apply_camera_to_time()
        self._upload_dynamic()
        self._update_hud()
        self.update()

    def set_gauges_visible(self, on: bool) -> None:      # 兼容 TrackMapWidget API
        return

    def set_regions(self, regions: Sequence[dict[str, Any]]) -> None:   # 兼容
        return

    def set_battery(self, t, volt, curr=None) -> None:                  # 兼容
        return

    # ---------------------------------------------------------------- 查询
    def gl_available(self) -> bool:
        return bool(self._gl_ok)

    def failure_reason(self) -> str:
        return self._gl_reason

    def model_info(self) -> dict[str, Any]:
        return {"id": self._model_id, "label": m3.model_label(self._model_id),
                "auto": bool(self._model_auto), "basis": self._model_basis,
                "evidence": dict(self._guess.evidence)}

    def visible_tracks(self) -> list[str]:
        return [t.key for t in self._tracks if t.visible]

    def state(self) -> dict[str, Any]:
        return {"available": self._gl_ok, "reason": self._gl_reason,
                "mode": self._mode, "tracks": len(self._tracks),
                "visible": self.visible_tracks(), "time": self._time,
                "model": self.model_info(), "camera": dict(
                    yaw=round(self._cam.yaw, 1),
                    heading=round(self._cam.view_heading(), 1),
                    pitch=round(self._cam.pitch, 1),
                    distance=round(self._cam.distance, 2)),
                "options": dict(self._opts),
                "ground": (self._ground_meta.key() if self._ground_meta else None),
                "dem": {"enabled": bool(self._opts.get("map3d_terrain")),
                        "failed": bool(self._dem_failed),
                        "coverage": (self._dem_meta.key() if self._dem_meta else None),
                        "tiles": len(self._dem_loaded),
                        "reference": round(float(self._dem_ref), 2)},
                "radar": self.radar_info(),
                "color_mode": str(self._opts.get("map3d_color")),
                "color_range": (round(self._color_range[0], 3)
                                if math.isfinite(self._color_range[0]) else None,
                                round(self._color_range[1], 3)
                                if math.isfinite(self._color_range[1]) else None),
                "penetration": int(self._penetration_count),
                "waypoints": len(self._waypoints),
                "points": int(sum(len(t) for t in self._tracks))}

    def export_png(self, path: str) -> bool:
        try:
            ok = bool(self.grab().save(path, "PNG"))
            if not ok:
                log.warning("3D PNG 保存失败: %s", path)
            return ok
        except Exception as exc:                       # noqa: BLE001
            log.exception("3D 导出 PNG 异常: %s", exc)
            return False

    def fit_view(self, animate: bool = False) -> None:
        lo, hi = self._bbox()
        if not animate:
            self._cam_fly.stop()
            self._cam.frame(lo, hi)
            if self._cam.pitch < 5.0:
                self._cam.pitch = 32.0
            self.update()
            return
        probe = gm.OrbitCamera(
            target=list(self._cam.target),
            distance=self._cam.distance,
            yaw=self._cam.yaw,
            pitch=self._cam.pitch,
        )
        probe.frame(lo, hi)
        if probe.pitch < 5.0:
            probe.pitch = 32.0
        self._cam_fly.fly(
            self._cam,
            yaw=probe.yaw,
            pitch=probe.pitch,
            distance=probe.distance,
            target=probe.target,
            on_step=self._on_cam_anim_step,
            duration_ms=320,
        )

    def _on_cam_anim_step(self) -> None:
        self._upload_dynamic()
        self._update_hud()
        self.update()

    # ================================================================ 场景构建
    def _rebuild_tracks_from_entries(self) -> None:
        out: list[_Track3D] = []
        for i, item in enumerate(self._entries):
            tr = item.get("tr")
            if tr is None or not hasattr(tr, "t"):
                continue
            try:
                t = np.asarray(tr.t, dtype=np.float64)
                e = np.asarray(tr.e, dtype=np.float64)
                n = np.asarray(tr.n, dtype=np.float64)
                u = np.asarray(tr.u, dtype=np.float64)
                alt = np.asarray(getattr(tr, "alt", np.empty(0)), dtype=np.float64)
                spd = np.asarray(getattr(tr, "speed", np.empty(0)), dtype=np.float64)
                lat = np.asarray(getattr(tr, "lat", np.empty(0)), dtype=np.float64)
                lon = np.asarray(getattr(tr, "lon", np.empty(0)), dtype=np.float64)
            except Exception:                          # noqa: BLE001 坏轨迹不拖垮 3D
                log.debug("3D 轨迹数据无效: %s", item.get("key"), exc_info=True)
                continue
            k = min(t.size, e.size, n.size, u.size)
            if k < 2:
                continue
            t, e, n, u = t[:k], e[:k], n[:k], u[:k]
            lat = lat[:k] if lat.size >= k else np.full(k, np.nan)
            lon = lon[:k] if lon.size >= k else np.full(k, np.nan)
            if alt.size >= k:
                alt = alt[:k]
                u = np.where(np.isfinite(u) & (np.abs(u) > 1e-9), u, alt)
            u = np.where(np.isfinite(u), u, 0.0)
            if spd.size < k:
                spd = np.full(k, np.nan)
            ok = np.isfinite(e) & np.isfinite(n) & np.isfinite(t)
            if not bool(ok.any()):
                continue
            e, n, u, t = e[ok], n[ok], u[ok], t[ok]
            lat, lon = lat[ok], lon[ok]
            spd = spd[ok] if spd.size == ok.size else np.full(t.size, np.nan)
            if t.size > self.MAX_POINTS:
                idx = np.unique(np.linspace(0, t.size - 1, self.MAX_POINTS).round().astype(int))
                e, n, u, t = e[idx], n[idx], u[idx], t[idx]
                lat, lon = lat[idx], lon[idx]
                spd = spd[idx] if spd.size >= idx.max() + 1 else spd[:idx.size]
            dt = np.diff(t)
            du = np.diff(u)
            if t.size >= 2:
                c = np.where(np.abs(dt) > 1e-9, du / np.maximum(1e-9, dt), 0.0)
                climb = np.concatenate(([c[0]], c))
            else:
                climb = np.zeros(t.size)
            color = QtGui.QColor(str(item.get("color") or TRACK_COLORS[i % len(TRACK_COLORS)]))
            if not color.isValid():
                color = QtGui.QColor(TRACK_COLORS[i % len(TRACK_COLORS)])
            vis = item.get("visible", True)
            if self._visible is not None:
                vis = str(item.get("key")) in self._visible
            out.append(_Track3D(
                key=str(item.get("key") or f"T{i}"), label=str(item.get("label") or ""),
                color=color, primary=bool(item.get("primary", i == 0)),
                visible=bool(vis), t=t, e=e, n=n, u=u, speed=spd,
                lat=lat, lon=lon, climb=climb))
        self._tracks = out
        self._refresh_track_series()

    def _refresh_track_series(self) -> None:
        """把振动/电压/模式序列按轨迹时间轴插值到每个点。"""
        for tr in self._tracks:
            if self._vibe_t.size >= 2 and tr.t.size:
                tr.vibe = np.interp(tr.t, self._vibe_t, self._vibe_v)
            else:
                tr.vibe = np.full(tr.t.size, np.nan)
            if self._volt_t.size >= 2 and tr.t.size:
                tr.volt = np.interp(tr.t, self._volt_t, self._volt_v)
            else:
                tr.volt = np.full(tr.t.size, np.nan)
            if self._mode_t.size and tr.t.size:
                idx = np.searchsorted(self._mode_t, tr.t, side="right") - 1
                idx = np.clip(idx, 0, max(0, len(self._mode_names) - 1))
                tr.mode_name = [self._mode_names[int(k)] if self._mode_names else ""
                                for k in idx]
            else:
                tr.mode_name = []

    def _detect_origin(self) -> tuple[float, float]:
        for item in self._entries:
            tr = item.get("tr")
            for attr in ("origin", "home"):
                o = getattr(tr, attr, None)
                if isinstance(o, (tuple, list)) and len(o) >= 2:
                    try:
                        la, lo = float(o[0]), float(o[1])
                        if math.isfinite(la) and math.isfinite(lo):
                            return (la, lo)
                    except (TypeError, ValueError):
                        pass
            lat = np.asarray(getattr(tr, "lat", np.empty(0)), dtype=np.float64)
            lon = np.asarray(getattr(tr, "lon", np.empty(0)), dtype=np.float64)
            m = np.isfinite(lat) & np.isfinite(lon)
            if bool(m.any()):
                return (float(lat[m][0]), float(lon[m][0]))
        return (float("nan"), float("nan"))

    def _visible_tracks(self) -> list[_Track3D]:
        if self._visible is None:
            return [t for t in self._tracks if t.visible]
        return [t for t in self._tracks if t.visible]

    def _bbox(self) -> tuple[np.ndarray, np.ndarray]:
        tracks = self._visible_tracks() or self._tracks
        if not tracks:
            return np.array([-50.0, -50.0, 0.0]), np.array([50.0, 50.0, 30.0])
        es = np.concatenate([t.e for t in tracks])
        ns = np.concatenate([t.n for t in tracks])
        us = np.concatenate([t.u for t in tracks])
        valid = np.isfinite(es) & np.isfinite(ns) & np.isfinite(us)
        if not bool(valid.any()):
            return np.array([-50.0, -50.0, 0.0]), np.array([50.0, 50.0, 30.0])
        es, ns, us = es[valid], ns[valid], us[valid]
        lo = np.array([float(es.min()), float(ns.min()), min(0.0, float(us.min()))])
        hi = np.array([float(es.max()), float(ns.max()), max(1.0, float(us.max()))])
        span = hi - lo
        pad = np.maximum(span * 0.08, np.array([2.0, 2.0, 1.0]))
        return lo - pad, hi + pad

    def _extent(self) -> float:
        lo, hi = self._bbox()
        return max(5.0, float(np.linalg.norm(hi - lo)))

    # ================================================================ 机型
    def _refresh_model(self) -> None:
        manual = str(self._opts.get("map3d_model") or "auto")
        if manual != "auto" and manual in m3.MODELS:
            mid, auto, basis = manual, False, "手动指定（设置 / 3D 工具栏）"
        else:
            guess = m3.detect_model(self._params)
            self._guess = guess
            mid, auto, basis = guess.model_id, True, guess.basis
        if mid not in m3.MODELS:
            mid, auto, basis = "arrow", True, "未知机型，退回通用箭头"
        if mid != self._model_id or auto != self._model_auto or basis != self._model_basis:
            self._model_id, self._model_auto, self._model_basis = mid, auto, basis
            self.modelChanged.emit(mid)

    # ================================================================ 相机
    def _apply_camera_to_time(self) -> None:
        mode = str(self._opts.get("map3d_camera") or "orbit")
        if mode not in ("follow", "chase"):
            return
        p = self._current_point()
        if p is None:
            return
        self._cam.target = p.copy()
        if mode == "chase":
            hdg = self._current_heading()
            if math.isfinite(hdg):
                self._cam.yaw = (hdg + 180.0 + 180.0) % 360.0 - 180.0
            self._cam.pitch = 18.0

    def _current_point(self) -> Optional[np.ndarray]:
        tracks = self._visible_tracks() or self._tracks
        primary = next((t for t in tracks if t.primary), tracks[0] if tracks else None)
        if primary is None:
            if self._alt_t.size and math.isfinite(float(self._time)):
                i = int(np.searchsorted(self._alt_t, self._time))
                i = max(0, min(i, self._alt_t.size - 1))
                return np.array([0.0, 0.0, float(self._alt_v[i])])
            return None
        return primary.interp(float(self._time))

    def _ground_track_heading(self) -> float:
        """无飞控姿态时按主轨迹相邻点估算地迹方位角（度，[0, 360)，0=正北）。"""
        tracks = self._visible_tracks() or self._tracks
        primary = next((t for t in tracks if t.primary), tracks[0] if tracks else None)
        if primary is None or primary.t.size < 2 or not math.isfinite(float(self._time)):
            return float("nan")
        i = int(np.searchsorted(primary.t, self._time))
        i = max(1, min(i, primary.t.size - 1))
        de = float(primary.e[i] - primary.e[i - 1])
        dn = float(primary.n[i] - primary.n[i - 1])
        if abs(de) < 1e-9 and abs(dn) < 1e-9:
            return float("nan")
        return math.degrees(math.atan2(de, dn)) % 360.0

    def _current_heading(self) -> float:
        """返回当前时刻机头航向（度，[0, 360)）：优先平滑插值 ATT/ANG，否则退回地迹方位。"""
        _r, _p, yaw = gm.interp_attitude(
            float(self._time), self._att_t, self._att_roll,
            self._att_pitch, self._att_yaw, max_gap_s=2.0)
        if math.isfinite(yaw):
            return yaw % 360.0
        return self._ground_track_heading()

    def _current_attitude_detail(self) -> tuple[float, float, float, str]:
        """返回 (roll, pitch, yaw, source)；source 为 '飞控' / '地迹' / ''。"""
        roll, pitch, yaw = gm.interp_attitude(
            float(self._time), self._att_t, self._att_roll,
            self._att_pitch, self._att_yaw, max_gap_s=2.0)
        if math.isfinite(yaw):
            return (0.0 if not math.isfinite(roll) else roll,
                    0.0 if not math.isfinite(pitch) else pitch,
                    yaw % 360.0, "飞控")
        gt = self._ground_track_heading()
        if math.isfinite(gt):
            return (0.0, 0.0, gt, "地迹")
        return (0.0, 0.0, 0.0, "")

    def _current_attitude(self) -> tuple[float, float, float]:
        """返回 (roll, pitch, yaw)；ATT 用最短角平滑插值，无数据时用地迹方位兜底。"""
        roll, pitch, yaw, _src = self._current_attitude_detail()
        return (roll, pitch, yaw)

    # ================================================================ 地面
    def _wgs_bbox(self) -> Optional[tuple[float, float, float, float]]:
        lats: list[np.ndarray] = []
        lons: list[np.ndarray] = []
        for item in self._entries:
            tr = item.get("tr")
            if tr is None:
                continue
            la = np.asarray(getattr(tr, "lat", np.empty(0)), dtype=np.float64)
            lo = np.asarray(getattr(tr, "lon", np.empty(0)), dtype=np.float64)
            m = np.isfinite(la) & np.isfinite(lo)
            if bool(m.any()):
                lats.append(la[m])
                lons.append(lo[m])
        if not lats:
            return None
        la = np.concatenate(lats)
        lo = np.concatenate(lons)
        if la.size == 0:
            return None
        return (float(la.min()), float(la.max()), float(lo.min()), float(lo.max()))

    def _ground_meta_for_bbox(self, lat0: float, lat1: float,
                              lon0: float, lon1: float,
                              datum: str, max_tiles: int,
                              max_zoom: int = 18,
                              min_zoom: int = 6) -> Optional[_GroundMeta]:
        """按经纬度包围盒与瓦片预算选出合适缩放级的地面瓦片网格元数据。"""
        cs = []
        for la, lo in ((lat0, lon0), (lat0, lon1), (lat1, lon0), (lat1, lon1)):
            try:
                gl, go = tm.convert_pair(la, lo, datum)
            except Exception:                          # noqa: BLE001 未知基准按 WGS
                gl, go = la, lo
            cs.append((gl, go))
        dlat0 = min(c[0] for c in cs)
        dlat1 = max(c[0] for c in cs)
        dlon0 = min(c[1] for c in cs)
        dlon1 = max(c[1] for c in cs)

        z_hi = int(min(max_zoom, getattr(self._src, "max_zoom", 18)))
        z_lo = max(1, min(z_hi, int(min_zoom)))
        z = z_hi
        x0 = y0 = x1 = y1 = 0
        while z > z_lo:
            x0, y0, _, _ = tm.lonlat_to_tile(dlat0, dlon0, z)
            x1, y1, _, _ = tm.lonlat_to_tile(dlat1, dlon1, z)
            x0, x1 = sorted((x0, x1))
            y0, y1 = sorted((y0, y1))
            if (x1 - x0 + 1) * (y1 - y0 + 1) <= max_tiles:
                break
            z -= 1
        else:
            x0, y0, _, _ = tm.lonlat_to_tile(dlat0, dlon0, z)
            x1, y1, _, _ = tm.lonlat_to_tile(dlat1, dlon1, z)
            x0, x1 = sorted((x0, x1))
            y0, y1 = sorted((y0, y1))
        cols, rows = x1 - x0 + 1, y1 - y0 + 1
        if cols <= 0 or rows <= 0:
            return None
        return _GroundMeta(z=z, x0=x0, y0=y0, cols=cols, rows=rows,
                           px0=float(x0 * tm.TILE_SIZE), px1=float((x1 + 1) * tm.TILE_SIZE),
                           py0=float(y0 * tm.TILE_SIZE), py1=float((y1 + 1) * tm.TILE_SIZE),
                           datum=datum)

    def _prepare_ground(self) -> None:
        """为 geodetic 场景拼双层地面影像（近景高清 + 远景地形全貌）与 DEM；local 清纹理。"""
        if self._mode != MODE_GEODETIC:
            self._ground_meta = None
            self._ground_image = None
            self._ground_far_meta = None
            self._ground_far_image = None
            self._ground_radius_m = 0.0
            self._dem_meta = None
            self._dem_h = None
            self._dem_loaded.clear()
            self._dem_requested.clear()
            self._dem_timer.stop()
            if self._b_ground is not None:
                self._b_ground.upload(None)
            if self._b_ground_far is not None:
                self._b_ground_far.upload(None)
            return
        bbox = self._wgs_bbox()
        if bbox is None:
            self._ground_meta = None
            self._ground_image = None
            self._ground_far_meta = None
            self._ground_far_image = None
            self._ground_radius_m = 0.0
            return
        lat0, lat1, lon0, lon1 = bbox
        clat = 0.5 * (lat0 + lat1)
        clon = 0.5 * (lon0 + lon1)
        deg_lat = 1.0 / 111320.0
        deg_lon = 1.0 / (111320.0 * max(0.2, math.cos(math.radians(clat))))
        span_m = max((lat1 - lat0) / deg_lat, (lon1 - lon0) / deg_lon, 50.0)

        # 近景高清范围：至少在轨迹外扩 220 m，确保飞行区与周边建筑清晰
        near_pad_m = max(span_m * 0.45, 220.0)
        n_lat0, n_lat1 = lat0 - near_pad_m * deg_lat, lat1 + near_pad_m * deg_lat
        n_lon0, n_lon1 = lon0 - near_pad_m * deg_lon, lon1 + near_pad_m * deg_lon

        # 远景全景范围：至少半径 3.5 km（7 km × 7 km 全貌），长航线按 5× 轨迹跨度扩展
        far_half_m = min(self.FAR_TERRAIN_MAX_HALF_M,
                         max(span_m * 5.0, self.FAR_TERRAIN_MIN_HALF_M))
        f_lat0, f_lat1 = clat - far_half_m * deg_lat, clat + far_half_m * deg_lat
        f_lon0, f_lon1 = clon - far_half_m * deg_lon, clon + far_half_m * deg_lon

        # DEM 按远景全景范围统一拉取：近远两层共用同一份高程与基准，接缝零落差
        self._prepare_dem(f_lat0, f_lat1, f_lon0, f_lon1)

        datum = str(getattr(self._src, "datum", "WGS84") or "WGS84")
        near_meta = self._ground_meta_for_bbox(
            n_lat0, n_lat1, n_lon0, n_lon1, datum,
            max_tiles=self.MAX_GROUND_TILES, max_zoom=18, min_zoom=10)
        far_max_z = max(6, (near_meta.z - 2) if near_meta is not None else 15)
        far_meta = self._ground_meta_for_bbox(
            f_lat0, f_lat1, f_lon0, f_lon1, datum,
            max_tiles=self.MAX_FAR_GROUND_TILES, max_zoom=far_max_z, min_zoom=6)
        if far_meta is not None and near_meta is not None and far_meta.z >= near_meta.z:
            far_meta = None

        # 1. 远景全景层
        if far_meta is not None:
            if far_meta.key() != self._ground_far_key or self._ground_far_image is None:
                self._ground_far_key = far_meta.key()
                self._ground_far_meta = far_meta
                self._ground_far_image = QtGui.QImage(
                    far_meta.cols * tm.TILE_SIZE, far_meta.rows * tm.TILE_SIZE,
                    QtGui.QImage.Format.Format_ARGB32)
                self._ground_far_image.fill(QtGui.QColor("#20262c"))
                self._tex_far_dirty = True
            self._request_tiles(far_meta)
            z_bias = -max(0.25, far_half_m * 0.00015)
            far_r = self._build_ground_mesh(far_meta, self._b_ground_far, z_bias=z_bias)
            self._blit_cached_tiles(far_meta, self._ground_far_image)
        else:
            self._ground_far_key = ()
            self._ground_far_meta = None
            self._ground_far_image = None
            far_r = 0.0
            if self._b_ground_far is not None:
                self._b_ground_far.upload(None)

        # 2. 近景高清层（有远景兜底时底色透明，未加载完的瓦片先透出远景）
        near_r = 0.0
        if near_meta is not None:
            if near_meta.key() != self._ground_key or self._ground_image is None:
                self._ground_key = near_meta.key()
                self._ground_meta = near_meta
                self._ground_image = QtGui.QImage(
                    near_meta.cols * tm.TILE_SIZE, near_meta.rows * tm.TILE_SIZE,
                    QtGui.QImage.Format.Format_ARGB32)
                self._ground_image.fill(
                    QtGui.QColor(0, 0, 0, 0) if far_meta is not None
                    else QtGui.QColor("#20262c"))
                self._tex_dirty = True
            self._request_tiles(near_meta)
            near_r = self._build_ground_mesh(near_meta, self._b_ground, z_bias=0.0)
            self._blit_cached_tiles(near_meta, self._ground_image)
        else:
            self._ground_key = ()
            self._ground_meta = None
            self._ground_image = None
            if self._b_ground is not None:
                self._b_ground.upload(None)

        self._ground_radius_m = max(far_r, near_r)

    # ---------------------------------------------------------------- DEM
    def _terrain_on(self) -> bool:
        return (self._mode == MODE_GEODETIC
                and bool(self._opts.get("map3d_terrain"))
                and self._dem_h is not None)

    def _prepare_dem(self, lat0: float, lat1: float, lon0: float, lon1: float) -> None:
        """选 DEM 覆盖范围并异步拉取；失败/离线时留给上层退回平面。"""
        if self._mode != MODE_GEODETIC or not bool(self._opts.get("map3d_terrain")):
            self._dem_meta = None
            self._dem_h = None
            self._dem_loaded.clear()
            self._dem_requested.clear()
            self._dem_timer.stop()
            return
        cov = dem.dem_range_for_bbox(lat0, lat1, lon0, lon1, max_tiles=36)
        if self._dem_meta is None or cov.key() != self._dem_meta.key() or self._dem_h is None:
            self._dem_meta = cov
            self._dem_h = np.full((cov.height_px, cov.width_px), np.nan, dtype=np.float32)
            self._dem_loaded.clear()
            self._dem_requested.clear()
            self._dem_failed = False
            self._dem_ref = 0.0
            self._dem_timer.start()
        cov = self._dem_meta
        if cov is None or self._dem_h is None:
            return
        for yy in range(cov.y0, cov.y0 + cov.rows):
            for xx in range(cov.x0, cov.x0 + cov.cols):
                if (xx, yy) in self._dem_loaded:
                    continue
                h = self._dem.request(cov.z, xx, yy)
                if h is not None:
                    self._dem_blit(cov, xx, yy, h)
        self._refresh_dem_ref()
        if len(self._dem_loaded) >= cov.cols * cov.rows:
            self._dem_timer.stop()

    def _dem_blit(self, cov: dem.DemCoverage, x: int, y: int,
                  heights: np.ndarray) -> None:
        if self._dem_h is None or heights is None or heights.size == 0:
            return
        rows, cols = heights.shape[:2]
        oy = (int(y) - cov.y0) * tm.TILE_SIZE
        ox = (int(x) - cov.x0) * tm.TILE_SIZE
        h, w = self._dem_h.shape[:2]
        if oy < 0 or ox < 0 or oy + rows > h or ox + cols > w:
            return
        self._dem_h[oy:oy + rows, ox:ox + cols] = heights
        self._dem_loaded.add((int(x), int(y)))

    def _refresh_dem_ref(self) -> None:
        if self._dem_h is None or self._dem_meta is None:
            self._dem_ref = 0.0
            return
        self._dem_ref = dem.pick_reference(
            self._dem_h, self._dem_meta, self._origin,
            bool(self._opts.get("map3d_terrain_anchor")))

    def _terrain_height(self, lat: float, lon: float) -> float:
        if not self._terrain_on() or self._dem_h is None or self._dem_meta is None:
            return 0.0
        try:
            return dem.terrain_relief(
                self._dem_h, self._dem_meta, lat, lon, self._dem_ref,
                float(self._opts.get("map3d_terrain_exag") or 1.0),
                float(self._opts.get("map3d_z_offset") or 0.0))
        except Exception:                          # noqa: BLE001 单点失败退平面
            return 0.0

    def _on_dem_tile(self, z: int, x: int, y: int, heights: object) -> None:
        cov = self._dem_meta
        if cov is None or int(z) != cov.z:
            return
        if not (cov.x0 <= int(x) < cov.x0 + cov.cols and
                cov.y0 <= int(y) < cov.y0 + cov.rows):
            return
        arr = np.asarray(heights, dtype=np.float32)
        self._dem_blit(cov, int(x), int(y), arr)
        self._dem_failed = False
        self._refresh_dem_ref()
        self._rebuild_static()
        self._update_hud()
        self.update()

    def _on_dem_failed(self, z: int, x: int, y: int, reason: str) -> None:
        log.debug("DEM 瓦片不可用 %s/%s/%s: %s", z, x, y, reason)

    def _on_dem_timeout(self) -> None:
        """12 s 内一张都没拿到 → 明确标记并回平面，不阻塞、不反复重试。"""
        if self._mode != MODE_GEODETIC or not bool(self._opts.get("map3d_terrain")):
            return
        if self._dem_meta is None or self._dem_loaded:
            return
        self._dem_failed = True
        log.warning("DEM 12s 内无可用瓦片（离线/超时），退回平面地面")
        self._rebuild_static()
        self._update_hud()
        self.update()

    def _dem_status_text(self) -> str:
        if not bool(self._opts.get("map3d_terrain")):
            return "地形：平面底图"
        if self._dem_failed:
            return "地形：DEM 不可用（离线/超时）→ 平面地面"
        if self._dem_h is None or self._dem_meta is None:
            return "地形：DEM 准备中…"
        cov = self._dem_meta
        got, total = len(self._dem_loaded), cov.cols * cov.rows
        if got == 0:
            return "地形：DEM 加载中…"
        anchor = "贴地锚定" if self._opts.get("map3d_terrain_anchor") else "不锚定"
        exag = float(self._opts.get("map3d_terrain_exag") or 1.0)
        zoff = float(self._opts.get("map3d_z_offset") or 0.0)
        return (f"地形：DEM z{cov.z}（{got}/{total} 瓦片）· 夸张 {exag:g}×"
                f" · Z {zoff:+.1f}m · {anchor}")

    def _request_tiles(self, meta: _GroundMeta) -> None:
        for yy in range(meta.y0, meta.y0 + meta.rows):
            for xx in range(meta.x0, meta.x0 + meta.cols):
                key = (self._src.name, meta.z, xx, yy)
                if key in self._ground_requested:
                    continue
                self._ground_requested.add(key)
                try:
                    self._tiles.request(self._src, meta.z, xx, yy)
                except Exception:                  # noqa: BLE001 网络层异常不影响 3D
                    log.debug("3D 瓦片请求失败 %s", key, exc_info=True)

    def _blit_cached_tiles(self, meta: _GroundMeta,
                           image: Optional[QtGui.QImage] = None) -> None:
        img = image if image is not None else self._ground_image
        if img is None:
            return
        p = QtGui.QPainter(img)
        try:
            for yy in range(meta.y0, meta.y0 + meta.rows):
                for xx in range(meta.x0, meta.x0 + meta.cols):
                    key = (self._src.name, meta.z, xx, yy)
                    try:
                        pm, _src = self._tiles.cached(key)
                    except Exception:              # noqa: BLE001
                        pm = None
                    if pm is None or pm.isNull():
                        continue
                    p.drawPixmap((xx - meta.x0) * tm.TILE_SIZE,
                                 (yy - meta.y0) * tm.TILE_SIZE, pm)
        finally:
            p.end()

    def _on_tile_ready(self, name: str, z: int, x: int, y: int,
                       pm: QtGui.QPixmap) -> None:
        if name != self._src.name or pm.isNull():
            return
        hit = False
        for meta, img, flag in (
            (self._ground_meta, self._ground_image, "_tex_dirty"),
            (self._ground_far_meta, self._ground_far_image, "_tex_far_dirty"),
        ):
            if meta is None or img is None or z != meta.z:
                continue
            if not (meta.x0 <= x < meta.x0 + meta.cols and meta.y0 <= y < meta.y0 + meta.rows):
                continue
            p = QtGui.QPainter(img)
            try:
                p.drawPixmap((x - meta.x0) * tm.TILE_SIZE, (y - meta.y0) * tm.TILE_SIZE, pm)
            finally:
                p.end()
            setattr(self, flag, True)
            hit = True
        if hit:
            self.update()

    def _build_ground_mesh(self, meta: _GroundMeta,
                           batch: Optional[_TexBatch] = None,
                           z_bias: float = 0.0) -> float:
        """贴图地面网格；顶点按瓦片像素反算经纬度，GCJ 底图也不会整体错位。

        平面模式 8×8；DEM 模式 64×64 并逐点采样高程。返回网格最远角点到原点的水平半径（米）。
        """
        tgt = batch if batch is not None else self._b_ground
        if tgt is None or not self._gl_ok:
            return 0.0
        terrain = self._terrain_on()
        n = 64 if terrain else 8
        world = float(tm.TILE_SIZE * (1 << meta.z))
        la0, lo0 = self._origin
        if not (math.isfinite(la0) and math.isfinite(lo0)):
            la0 = tm.mercatorY_toLat(0.5 * (meta.py0 + meta.py1) / world)
            lo0 = 0.5 * (meta.px0 + meta.px1) / world * 360.0 - 180.0
            self._origin = (float(la0), float(lo0))
        # 先算 (n+1)×(n+1) 格点，再按每格 2 个三角形（6 个顶点）组装 GL_TRIANGLES
        grid = np.empty((n + 1, n + 1, 5), dtype=np.float64)
        inv_n = 1.0 / float(n)
        span_x = max(1e-9, meta.px1 - meta.px0)
        span_y = max(1e-9, meta.py1 - meta.py0)
        is_gcj = meta.datum.upper() in ("GCJ02", "GCJ")
        for j in range(n + 1):
            fy = j * inv_n
            py = meta.py0 + (meta.py1 - meta.py0) * fy
            lat_d = tm.mercatorY_toLat(py / world)
            v = (py - meta.py0) / span_y
            for i in range(n + 1):
                fx = i * inv_n
                px = meta.px0 + (meta.px1 - meta.px0) * fx
                lon_d = px / world * 360.0 - 180.0
                try:
                    if is_gcj:
                        wla, wlo = tm.convert_pair(lat_d, lon_d, meta.datum, to_wgs=True)
                    else:
                        wla, wlo = lat_d, lon_d
                    e, nn = tm.enu_from_lonlat(wla, wlo, (la0, lo0))
                except Exception:              # noqa: BLE001 单点换算失败就用 0
                    wla, wlo = lat_d, lon_d
                    e, nn = 0.0, 0.0
                hgt = (self._terrain_height(wla, wlo) if terrain else 0.0) + float(z_bias)
                u = (px - meta.px0) / span_x
                grid[j, i] = (e, nn, hgt, u, v)
        p00 = grid[:-1, :-1]
        p10 = grid[:-1, 1:]
        p11 = grid[1:, 1:]
        p01 = grid[1:, :-1]
        tris = np.stack([p00, p10, p11, p00, p11, p01], axis=2).reshape(-1, 5)
        # 64×64 网格 = 24576 顶点 < 65535；直接断言，避免以后偷偷改成更大网格而溢出。
        expected = n * n * 6
        assert tris.shape[0] == expected, (tris.shape, expected)
        assert tris.shape[0] <= 65535, "地面网格超过 16 位索引上限，改用 32 位 IBO"
        tgt.upload(tris, GL.TRIANGLES)
        corners = (grid[0, 0, :2], grid[0, -1, :2], grid[-1, 0, :2], grid[-1, -1, :2])
        return max(float(math.hypot(float(c[0]), float(c[1]))) for c in corners)

    def _build_local_grid(self) -> None:
        """本地模式：自适应米制网格 + 原点 ENU 轴。"""
        if self._b_grid is None or not self._gl_ok:
            return
        lo, hi = self._bbox()
        span = max(float(hi[0] - lo[0]), float(hi[1] - lo[1]), 4.0)
        steps = (1.0, 2.0, 5.0, 10.0, 25.0, 50.0, 100.0, 200.0, 500.0, 1000.0,
                 2000.0, 5000.0)
        step = steps[-1]
        for s in steps:
            if span / s <= 24.0:
                step = s
                break
        e0 = math.floor(lo[0] / step) * step
        e1 = math.ceil(hi[0] / step) * step
        n0 = math.floor(lo[1] / step) * step
        n1 = math.ceil(hi[1] / step) * step
        segs: list[list[list[float]]] = []
        cols: list[list[float]] = []

        def _line(a, b, c) -> None:
            segs.append([a, b])
            cols.append([c, c])

        idx = 0
        x = e0
        while x <= e1 + 1e-6:
            major = abs((x / step) - round(x / step)) < 1e-6 and abs(round(x / step)) % 5 == 0
            _line([x, n0, 0.0], [x, n1, 0.0],
                  [0.40, 0.52, 0.62, 0.55 if major else 0.22])
            idx += 1
            x += step
        y = n0
        while y <= n1 + 1e-6:
            major = abs((y / step) - round(y / step)) < 1e-6 and abs(round(y / step)) % 5 == 0
            _line([e0, y, 0.0], [e1, y, 0.0],
                  [0.40, 0.52, 0.62, 0.55 if major else 0.22])
            y += step
        # 原点 ENU 轴
        alen = max(step * 2.0, span * 0.12)
        _line([0, 0, 0], [alen, 0, 0], [1.0, 0.32, 0.28, 0.95])
        _line([0, 0, 0], [0, alen, 0], [0.35, 1.0, 0.45, 0.95])
        _line([0, 0, 0], [0, 0, alen * 0.5], [0.35, 0.65, 1.0, 0.95])
        arr = np.concatenate([np.asarray(segs, dtype=np.float64),
                              np.asarray(cols, dtype=np.float64)], axis=2)
        self._b_grid.upload(arr, GL.LINES)

    # ================================================================ 轨迹/事件
    def _color_for(self, values: np.ndarray, lo: float, hi: float) -> np.ndarray:
        if values.size == 0:
            return np.empty((0, 4))
        span = max(1e-9, float(hi - lo))
        out = np.zeros((values.size, 4), dtype=np.float64)
        for i, v in enumerate(values):
            c = ramp_color((float(v) - lo) / span if math.isfinite(float(v)) else float("nan"))
            out[i] = (c.redF(), c.greenF(), c.blueF(), 1.0)
        return out

    def _track_slice(self, tr: _Track3D) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        mask = np.ones(tr.t.size, dtype=bool)
        if self._follow_time and math.isfinite(self._playhead):
            mask = tr.t <= float(self._playhead)
            if not bool(mask.any()):
                mask[0] = True
        return tr.e[mask], tr.n[mask], tr.u[mask], tr.t[mask], mask

    def _rebuild_tracks(self) -> None:
        for b in self._b_tracks:
            b.destroy()
        for b in self._b_curtains:
            b.destroy()
        self._b_tracks = []
        self._b_curtains = []
        if not (self._gl_ok and self._b_proj is not None and self._b_drops is not None):
            return
        vis = self._visible_tracks()
        if not vis:
            self._b_proj.upload(None)
            self._b_drops.upload(None)
            if self._b_penetration is not None:
                self._b_penetration.upload(None)
            self._penetration_count = 0
            self._color_range = (float("nan"), float("nan"))
            self._color_note = ""
            return
        mode = str(self._opts.get("map3d_color") or "track")
        spacing = float(self._opts.get("map3d_drop_spacing_m") or 8.0)
        self._penetration_count = 0
        proj: list[np.ndarray] = []
        proj_t: list[np.ndarray] = []
        drop: list[np.ndarray] = []
        drop_t: list[np.ndarray] = []
        pen: list[np.ndarray] = []
        pen_t: list[np.ndarray] = []
        flat_vals: list[np.ndarray] = []
        ranges: list[tuple[float, float]] = []
        note = ""

        # 统一预先算各模式的可视范围，颜色一致
        for tr in vis:
            vals, label, unit = self._mode_values(tr, mode)
            if vals.size and np.isfinite(vals).any():
                ranges.append((float(np.nanmin(vals)), float(np.nanmax(vals))))
                flat_vals.append(vals[np.isfinite(vals)])
            elif unit:
                note = f"无 {label} 数据，退回按轨迹配色"
        lo = min((r[0] for r in ranges), default=float("nan"))
        hi = max((r[1] for r in ranges), default=float("nan"))
        if math.isfinite(lo) and math.isfinite(hi) and abs(hi - lo) < 1e-9:
            hi = lo + 1.0
        self._color_range = (lo, hi)
        self._color_note = note

        for tr in vis:
            # 始终上传完整轨迹：播放裁剪由 shader 的 u_clip_mode/u_t_now 完成，
            # 这样播放推进只更新 uniform，且跟随模式不会把 VBO 永久截短。
            e, n, u, tt = tr.e, tr.n, tr.u, tr.t
            if e.size < 2:
                continue
            pts = np.stack([e, n, u], axis=1)
            cols = self._track_colors(tr, mode, lo, hi)
            batch = _Batch(self._fn, self._prog_color, GL.LINE_STRIP, has_t=True)
            batch.upload(_arr(pts, cols), GL.LINE_STRIP, t=tt)
            self._b_tracks.append(batch)

            zg = self._ground_z_series(tr, tr.t.size)
            # 地面投影：每两个相邻点一组（GL_LINES 不会像 LINE_STRIP 那样漏段）
            gp = np.stack([e, n, zg], axis=1)
            if gp.shape[0] >= 2:
                seg = np.stack([gp[:-1], gp[1:]], axis=1).reshape(-1, 3)
                pc = np.tile(np.array([tr.color.redF() * 0.55, tr.color.greenF() * 0.55,
                                       tr.color.blueF() * 0.55, 0.55]), (seg.shape[0], 1))
                proj.append(_arr(seg, pc))
                proj_t.append(np.stack([tt[:-1], tt[1:]], axis=1).reshape(-1))
            # 垂线：按累计米距抽稀，底端落到真实地形高程
            if bool(self._opts.get("map3d_drop_lines")):
                idx = gm.distance_decimate_indices(e, n, u, spacing_m=spacing, max_count=320)
                if idx.size:
                    a = np.stack([e[idx], n[idx], u[idx]], axis=1)
                    b = np.stack([e[idx], n[idx], zg[idx]], axis=1)
                    seg = np.stack([a, b], axis=1)
                    c = np.array([tr.color.redF(), tr.color.greenF(), tr.color.blueF(), 0.32])
                    drop.append(_arr(seg.reshape(-1, 3), c))
                    drop_t.append(np.repeat(tt[idx], 2))
                    if bool(self._opts.get("map3d_curtain")):
                        vb = np.empty((idx.size * 2, 7), dtype=np.float64)
                        vb[0::2, :3] = a
                        vb[1::2, :3] = b
                        vb[:, 3:7] = np.array([tr.color.redF(), tr.color.greenF(),
                                               tr.color.blueF(), 0.16])
                        cb = _Batch(self._fn, self._prog_color, GL.TRIANGLE_STRIP, has_t=True)
                        cb.upload(vb, GL.TRIANGLE_STRIP, t=np.repeat(tt[idx], 2))
                        self._b_curtains.append(cb)
            # 穿地检测：低于地形 2 m 的点（不含贴地 0 的正常点）
            below = penetration_mask(u, zg, 2.0)
            self._penetration_count += int(np.count_nonzero(below))
            if bool(below.any()) and gp.shape[0] >= 2:
                bad = below[:-1] | below[1:]
                if bool(bad.any()):
                    seg_t = np.stack([tt[:-1][bad], tt[1:][bad]], axis=1).reshape(-1)
                    # 轨迹本身标红（可能被地形遮挡）+ 地面投影标红（始终可见），两者互补。
                    traj = np.stack([e, n, u], axis=1)
                    for pts in (np.stack([traj[:-1][bad], traj[1:][bad]], axis=1).reshape(-1, 3),
                                np.stack([gp[:-1][bad], gp[1:][bad]], axis=1).reshape(-1, 3)):
                        pen.append(_arr(pts, np.array([1.0, 0.16, 0.12, 0.95])))
                        pen_t.append(seg_t)
        self._b_proj.upload(np.concatenate(proj, axis=0) if proj else None, GL.LINES,
                            t=np.concatenate(proj_t) if proj_t else None)
        self._b_drops.upload(np.concatenate(drop, axis=0) if drop else None, GL.LINES,
                             t=np.concatenate(drop_t) if drop_t else None)
        if self._b_penetration is not None:
            self._b_penetration.upload(np.concatenate(pen, axis=0) if pen else None,
                                       GL.LINES,
                                       t=np.concatenate(pen_t) if pen_t else None)

    def _ground_z_series(self, tr: _Track3D, n: int) -> np.ndarray:
        """每个轨迹点的真实地形高程；无经纬度/无 DEM 时返回 0。"""
        if not self._terrain_on() or tr.lat.size < n or tr.lon.size < n:
            return np.zeros(n, dtype=np.float64)
        out = np.zeros(n, dtype=np.float64)
        for i in range(n):
            out[i] = self._terrain_height(float(tr.lat[i]), float(tr.lon[i]))
        return out

    def _mode_values(self, tr: _Track3D, mode: str) -> tuple[np.ndarray, str, str]:
        if mode == "alt":
            return tr.u, "高度", "m"
        if mode == "speed":
            return tr.speed, "速度", "m/s"
        if mode == "climb":
            return tr.climb, "爬升率", "m/s"
        if mode == "vibe":
            return tr.vibe, "振动", "m/s²"
        if mode == "batt":
            return tr.volt, "电压", "V"
        return np.empty(0), "", ""

    def _track_colors(self, tr: _Track3D, mode: str, lo: float, hi: float) -> np.ndarray:
        if mode == "mode":
            if not tr.mode_name:
                return np.tile(np.array([tr.color.redF(), tr.color.greenF(),
                                         tr.color.blueF(), 1.0]), (tr.t.size, 1))
            out = np.zeros((tr.t.size, 4), dtype=np.float64)
            for i, name in enumerate(tr.mode_name):
                try:
                    c = QtGui.QColor(mcol.resolve(name))
                except Exception:                  # noqa: BLE001
                    c = tr.color
                out[i] = (c.redF(), c.greenF(), c.blueF(), 1.0)
            return out
        vals, _label, unit = self._mode_values(tr, mode)
        if vals.size >= tr.t.size and math.isfinite(lo) and math.isfinite(hi):
            return self._color_for(vals[:tr.t.size], lo, hi)
        return np.tile(np.array([tr.color.redF(), tr.color.greenF(),
                                 tr.color.blueF(), 1.0]), (tr.t.size, 1))

    def _rebuild_events(self) -> None:
        self._event_pos = np.empty((0, 3))
        self._event_col = np.empty((0, 4))
        self._event_t = np.empty(0)
        if not self._events:
            if self._b_events is not None:
                self._b_events.upload(None)
            return
        pos: list[list[float]] = []
        cols: list[list[float]] = []
        times: list[float] = []
        for ev in self._events:
            try:
                t = float(ev.get("t"))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(t):
                continue
            p = self._event_point(ev, t)
            if p is None:
                continue
            c = QtGui.QColor(SEV_COLORS.get(str(ev.get("severity", "warn")), "#f4a259"))
            pos.append([float(p[0]), float(p[1]), float(p[2])])
            cols.append([c.redF(), c.greenF(), c.blueF(), 1.0])
            times.append(t)
        if not pos:
            if self._b_events is not None:
                self._b_events.upload(None)
            return
        self._event_pos = np.asarray(pos, dtype=np.float64)
        self._event_col = np.asarray(cols, dtype=np.float64)
        self._event_t = np.asarray(times, dtype=np.float64)
        if self._b_events is None or not self._gl_ok:
            return
        with self._gl_context() as ok:
            if not ok:
                return
            self._upload_events_gl()

    def _upload_events_gl(self) -> None:
        """事件钉子：竖杆 + 顶部三轴十字（需在 GL 上下文中调用）。"""
        if self._b_events is None or not self._event_pos.size:
            return
        ext = self._extent()
        cs = max(0.6, min(3.0, ext * 0.006))
        segs: list[np.ndarray] = []
        seg_cols: list[np.ndarray] = []
        for p, c in zip(self._event_pos, self._event_col):
            base = np.array([p[0], p[1], 0.0])
            segs.append(np.array([[base, p]], dtype=np.float64))
            seg_cols.append(np.array([[c, c]], dtype=np.float64))
            # 顶部三轴十字
            for d in ((cs, 0, 0), (0, cs, 0), (0, 0, cs)):
                q = p + np.asarray(d)
                segs.append(np.array([[p - np.asarray(d), q]], dtype=np.float64))
                seg_cols.append(np.array([[c, c]], dtype=np.float64))
        seg = np.concatenate(segs, axis=0)
        col = np.concatenate(seg_cols, axis=0)
        self._b_events.upload(_arr(seg.reshape(-1, 3), col.reshape(-1, 4)), GL.LINES)

    def _rebuild_radar(self) -> None:
        """RFND/TERR 真实地面剖面。禁用/无数据时清空批次，不报错。"""
        if self._b_radar is None or self._b_radar_ties is None or not self._gl_ok:
            return
        with self._gl_context() as ok:
            if not ok:
                return
            self._upload_radar_gl()

    def _upload_radar_gl(self) -> None:
        """真实地面折线 + 少量垂线（需在 GL 上下文中调用）。"""
        if self._b_radar is None or self._b_radar_ties is None:
            return
        if not bool(self._opts.get("map3d_rfnd_profile")) or self._radar_t.size < 2:
            self._b_radar.upload(None)
            self._b_radar_ties.upload(None)
            return
        tracks = self._visible_tracks() or self._tracks
        primary = next((x for x in tracks if x.primary), tracks[0] if tracks else None)
        if primary is None or primary.t.size < 2:
            self._b_radar.upload(None)
            self._b_radar_ties.upload(None)
            return
        tt = np.asarray(self._radar_t, dtype=np.float64)
        gg = np.asarray(self._radar_g, dtype=np.float64)
        ok = np.isfinite(tt) & np.isfinite(gg)
        ok &= (tt >= float(primary.t[0])) & (tt <= float(primary.t[-1]))
        tt, gg = tt[ok], gg[ok]
        if tt.size < 2:
            self._b_radar.upload(None)
            self._b_radar_ties.upload(None)
            return
        e = np.interp(tt, primary.t, primary.e)
        n = np.interp(tt, primary.t, primary.n)
        u = np.interp(tt, primary.t, primary.u)
        pts = np.stack([e, n, gg], axis=1)
        self._b_radar.upload(_arr(pts, np.array([1.0, 0.52, 0.12, 0.95])), GL.LINE_STRIP)
        stride = max(1, int(tt.size) // 120)
        idx = np.arange(0, tt.size, stride)
        dz = np.abs(u[idx] - gg[idx])
        keep = dz > 0.25
        if not bool(keep.any()):
            self._b_radar_ties.upload(None)
            return
        idx = idx[keep]
        top = np.stack([e[idx], n[idx], u[idx]], axis=1)
        bot = np.stack([e[idx], n[idx], gg[idx]], axis=1)
        ties = np.stack([top, bot], axis=1)
        self._b_radar_ties.upload(
            _arr(ties.reshape(-1, 3), np.array([1.0, 0.72, 0.32, 0.38])), GL.LINES)

    def _rebuild_waypoints(self) -> None:
        """规划航线（CMD）+ Home 标记；无数据/无 GPS 时清空。"""
        if self._b_waypoints is None or self._b_home is None:
            return
        if (not bool(self._opts.get("map3d_show_waypoints"))
                or self._mode != MODE_GEODETIC or not self._waypoints):
            self._b_waypoints.upload(None)
            if self._mode == MODE_GEODETIC:
                self._upload_home_marker()
            else:
                self._b_home.upload(None)
            return
        la0, lo0 = self._origin
        if not (math.isfinite(la0) and math.isfinite(lo0)):
            self._b_waypoints.upload(None)
            return
        pts: list[np.ndarray] = []
        bases: list[float] = []
        for wp in self._waypoints:
            try:
                la, lo = float(wp.get("lat")), float(wp.get("lon"))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(la) and math.isfinite(lo)):
                continue
            e, n = tm.enu_from_lonlat(la, lo, (la0, lo0))
            z0 = self._terrain_height(la, lo)
            alt = wp.get("alt")
            try:
                z = float(alt) if alt is not None else float("nan")
            except (TypeError, ValueError):
                z = float("nan")
            if not math.isfinite(z):
                z = z0 + 1.0
            pts.append(np.array([e, n, z], dtype=np.float64))
            bases.append(float(z0))
        if len(pts) < 2:
            self._b_waypoints.upload(None)
            self._upload_home_marker()
            return
        segs: list[np.ndarray] = []
        for i in range(len(pts) - 1):
            if i % 2 == 0:                          # 黄色虚线
                segs.append(np.array([[pts[i], pts[i + 1]]], dtype=np.float64))
        for i, p in enumerate(pts):
            # 编号竖杆：地面 → 航点；顶部短横杆便于肉眼计数
            segs.append(np.array([[[p[0], p[1], bases[i]], p]], dtype=np.float64))
            segs.append(np.array([[[p[0] - 1.0, p[1], p[2]],
                                   [p[0] + 1.0, p[1], p[2]]]], dtype=np.float64))
        seg = np.concatenate(segs, axis=0)
        self._b_waypoints.upload(
            _arr(seg.reshape(-1, 3), np.array([1.0, 0.82, 0.22, 0.95])), GL.LINES)
        self._upload_home_marker()

    def _upload_home_marker(self) -> None:
        if self._b_home is None:
            return
        la0, lo0 = self._origin
        if not (math.isfinite(la0) and math.isfinite(lo0)):
            self._b_home.upload(None)
            return
        z = self._terrain_height(la0, lo0)
        s = max(1.5, self._extent() * 0.015)
        segs = [np.array([[[-s, 0, z], [s, 0, z]],
                          [[0, -s, z], [0, s, z]],
                          [[0, 0, z], [0, 0, z + s * 3.0]],
                          [[-s * 0.5, 0, z + s * 3.0], [s * 0.5, 0, z + s * 3.0]]],
                         dtype=np.float64)]
        cols = [np.tile(np.array([0.25, 1.0, 0.45, 0.95]), (4 * 2, 1))]
        # 起飞/降落点（主轨迹首末点）
        tracks = self._visible_tracks() or self._tracks
        primary = next((t for t in tracks if t.primary), tracks[0] if tracks else None)
        if primary is not None and primary.t.size >= 2:
            for idx, col in ((0, (0.25, 0.95, 1.0, 0.95)),
                             (primary.t.size - 1, (1.0, 0.55, 0.2, 0.95))):
                p = np.array([primary.e[idx], primary.n[idx], primary.u[idx]])
                segs.append(np.array([[[p[0] - s, p[1], p[2]], [p[0] + s, p[1], p[2]]],
                                      [[p[0], p[1] - s, p[2]], [p[0], p[1] + s, p[2]]]],
                                     dtype=np.float64))
                cols.append(np.tile(np.array(col), (4, 1)))
        seg = np.concatenate(segs, axis=0)
        color = np.concatenate(cols, axis=0)
        self._b_home.upload(_arr(seg.reshape(-1, 3), color), GL.LINES)

    def _rebuild_ruler(self) -> None:
        """原点竖直高度标尺（Z 轴），按包围盒自动选刻度。"""
        if self._b_ruler is None:
            return
        lo, hi = self._bbox()
        top = max(5.0, float(hi[2]) * 0.6, self._extent() * 0.08)
        steps = (0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000)
        step = next((s for s in steps if top / s <= 8), 1000.0)
        segs: list[np.ndarray] = [np.array([[0, 0, 0], [0, 0, top]], dtype=np.float64)]
        z = 0.0
        while z <= top + 1e-6:
            w = 1.2 if abs(z / step) % 5 < 1e-6 else 0.6
            segs.append(np.array([[0, 0, z], [w, 0, z]], dtype=np.float64))
            z += step
        seg = np.concatenate(segs, axis=0)
        self._b_ruler.upload(
            _arr(seg, np.array([0.45, 0.85, 1.0, 0.75])), GL.LINES)

    def _event_point(self, ev: dict[str, Any], t: float) -> Optional[np.ndarray]:
        lat = ev.get("lat")
        lon = ev.get("lon")
        la0, lo0 = self._origin
        try:
            if lat is not None and lon is not None and math.isfinite(float(lat)) \
                    and math.isfinite(float(lon)) and math.isfinite(la0):
                e, n = tm.enu_from_lonlat(float(lat), float(lon), (la0, lo0))
                u = self._alt_at_time(t)
                return np.array([e, n, u], dtype=np.float64)
        except (TypeError, ValueError):
            pass
        tracks = self._visible_tracks() or self._tracks
        primary = next((x for x in tracks if x.primary), tracks[0] if tracks else None)
        if primary is None:
            return None
        return primary.interp(t)

    def _alt_at_time(self, t: float) -> float:
        tracks = self._visible_tracks() or self._tracks
        primary = next((x for x in tracks if x.primary), tracks[0] if tracks else None)
        if primary is not None:
            p = primary.interp(t)
            if p is not None:
                return float(p[2])
        if self._alt_t.size:
            i = int(np.searchsorted(self._alt_t, t))
            i = max(0, min(i, self._alt_t.size - 1))
            v = float(self._alt_v[i])
            return v if math.isfinite(v) else 0.0
        return 0.0

    # ================================================================ 动态批次
    def _upload_dynamic(self) -> None:
        if not self._gl_ok:
            return
        with self._gl_context() as ok:
            if not ok:
                return
            self._upload_dynamic_gl()

    def _upload_dynamic_gl(self) -> None:
        """游标点 / 速度矢量。帧间高频调用，只重传几十个顶点。"""
        if not self._gl_ok:
            return
        if self._b_cursor is None:
            self._b_cursor = _Batch(self._fn, self._prog_color, GL.POINTS)
            self._batches.append(self._b_cursor)
        self._b_cursor.upload(np.array([[0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 1.0]],
                                       dtype=np.float64), GL.POINTS)
        if self._b_speed is None:
            self._b_speed = _Batch(self._fn, self._prog_color, GL.LINES)
            self._batches.append(self._b_speed)
        if not bool(self._opts.get("map3d_speed_vector")):
            self._b_speed.upload(None)
            return
        p = self._current_point()
        tracks = self._visible_tracks() or self._tracks
        primary = next((x for x in tracks if x.primary), tracks[0] if tracks else None)
        if p is None or primary is None or primary.t.size < 2:
            self._b_speed.upload(None)
            return
        i = int(np.searchsorted(primary.t, self._time))
        i = max(1, min(i, primary.t.size - 1))
        de = float(primary.e[i] - primary.e[i - 1])
        dn = float(primary.n[i] - primary.n[i - 1])
        du = float(primary.u[i] - primary.u[i - 1])
        dt = float(primary.t[i] - primary.t[i - 1])
        if abs(dt) < 1e-9:
            self._b_speed.upload(None)
            return
        v = np.array([de, dn, du]) / dt
        nv = float(np.linalg.norm(v))
        if nv < 1e-6:
            self._b_speed.upload(None)
            return
        ext = self._extent()
        ln = max(1.0, min(ext * 0.2, nv * 3.0))
        tip = p + v / nv * ln
        seg = np.array([[p[0], p[1], p[2]], [tip[0], tip[1], tip[2]]], dtype=np.float64)
        self._b_speed.upload(_arr(seg, np.array([1.0, 0.85, 0.25, 0.95])), GL.LINES)

    # ================================================================ GL
    @contextlib.contextmanager
    def _gl_context(self):
        """保证 GL 调用在正确上下文里。

        ``paintGL`` 之外（例如播放时 ``set_time`` 更新游标点）调用 GL 必须自己
        ``makeCurrent``；但 ``_rebuild_static`` 已经在上下文里，嵌套时不能再
        ``doneCurrent``，否则外层剩下的上传就落在无上下文的线程上。
        """
        if not self._gl_ok:
            yield False
            return
        if self._in_gl:
            yield True
            return
        try:
            self.makeCurrent()
        except Exception:                          # noqa: BLE001
            yield False
            return
        self._in_gl = True
        try:
            yield True
        finally:
            self._in_gl = False
            try:
                self.doneCurrent()
            except Exception:                      # noqa: BLE001
                pass

    def _fail(self, reason: str) -> None:
        self._gl_reason = str(reason)
        self._gl_ok = False
        log.warning("3D 视图不可用：%s", self._gl_reason)
        if not self._failed_once:
            self._failed_once = True
            QtCore.QTimer.singleShot(0, lambda: self.failed.emit(self._gl_reason))
        self.update()

    def _check_gl(self) -> None:
        if self._checked_gl:
            return
        self._checked_gl = True
        try:
            ok = bool(self.isValid())
        except Exception:                              # noqa: BLE001
            ok = False
        if not ok:
            self._fail("当前环境没有可用的 OpenGL 3.3 上下文（offscreen / 无显卡驱动 / "
                       "远程桌面），已自动回退 2D 地图")

    def showEvent(self, ev: QtGui.QShowEvent) -> None:      # noqa: N802
        super().showEvent(ev)
        QtCore.QTimer.singleShot(0, self._check_gl)
        self._hud.setGeometry(0, self._toolbar.height(),
                              max(1, self.width()), max(1, self.height() - self._toolbar.height()))
        self._hud.raise_()
        self._update_hud()

    def initializeGL(self) -> None:                         # noqa: N802
        self._in_gl = True
        try:
            ctx = self.context()
            if ctx is None or not ctx.isValid():
                raise RuntimeError("OpenGL 上下文无效")
            fn = QtOpenGL.QOpenGLFunctions_3_3_Core()
            if not fn.initializeOpenGLFunctions():
                raise RuntimeError("无法初始化 OpenGL 3.3 Core 函数")
            self._fn = fn
            self._prog_color = self._make_program(_VERT_COLOR, _FRAG_COLOR)
            self._prog_tex = self._make_program(_VERT_TEX, _FRAG_TEX)
            self._prog_sky = self._make_program(_VERT_SKY, _FRAG_SKY)
            # PySide6 6.12 的 setUniformValue(bytes, ...) 对部分重载会报 wrong argument values；
            # 统一在初始化时缓存 int uniformLocation（更稳也更快）。
            self._u_col_mvp = self._prog_color.uniformLocation("u_mvp")
            self._u_col_point = self._prog_color.uniformLocation("u_point")
            self._u_col_clip = self._prog_color.uniformLocation("u_clip_mode")
            self._u_col_tnow = self._prog_color.uniformLocation("u_t_now")
            self._u_col_trail = self._prog_color.uniformLocation("u_trail_sec")
            self._u_col_past = self._prog_color.uniformLocation("u_past_alpha")
            self._u_col_sel0 = self._prog_color.uniformLocation("u_sel_start")
            self._u_col_sel1 = self._prog_color.uniformLocation("u_sel_end")
            self._u_tex_mvp = self._prog_tex.uniformLocation("u_mvp")
            self._u_tex_tex = self._prog_tex.uniformLocation("u_tex")
            self._u_tex_tint = self._prog_tex.uniformLocation("u_tint")
            self._u_tex_bg = self._prog_tex.uniformLocation("u_bg")
            self._u_tex_edge = self._prog_tex.uniformLocation("u_edge")
            self._u_sky_top = self._prog_sky.uniformLocation("u_top")
            self._u_sky_bottom = self._prog_sky.uniformLocation("u_bottom")
            self._init_batches()
            self._gl_ok = True
            self._gl_reason = ""
            self._checked_gl = True
            try:
                ctx.aboutToBeDestroyed.connect(self._on_context_lost)
            except Exception:                      # noqa: BLE001
                pass
            if self._gl_debug:
                self._attach_gl_debug()
            self._rebuild_static()
            log.info("3D 视图 OpenGL 初始化完成")
        except Exception as exc:                       # noqa: BLE001 任何失败都降级
            self._fail(f"OpenGL 初始化失败：{exc}")
        finally:
            self._in_gl = False

    def _on_context_lost(self) -> None:
        """窗口重挂/上下文销毁：释放 GL 对象并标记下次 initializeGL 重建。"""
        log.info("3D OpenGL 上下文即将销毁，释放批次")
        self._gl_ok = False
        self._checked_gl = False
        for b in list(self._batches):
            try:
                b.destroy()
            except Exception:                      # noqa: BLE001
                pass
        self._batches.clear()
        self._b_tracks = []
        self._b_curtains = []
        self._b_model_tris.clear()
        self._b_model_lines.clear()
        self._tex = None
        self._fn = None
        self._prog_color = None
        self._prog_tex = None
        self._prog_sky = None

    def _attach_gl_debug(self) -> None:
        """APMLOG_GL_DEBUG=1 时把 KHR_debug 消息接入 logging；默认零开销。"""
        try:
            logger = QtOpenGL.QOpenGLDebugLogger(self)
            if not logger.initialize():
                log.debug("QOpenGLDebugLogger 初始化失败")
                return
            logger.messageLogged.connect(
                lambda m: log.info("GL debug: %s", m.message()))
            logger.startLogging()
            self._gl_logger = logger
            log.info("QOpenGLDebugLogger 已启用")
        except Exception as exc:                   # noqa: BLE001
            log.debug("QOpenGLDebugLogger 不可用: %s", exc)

    def _set_f(self, prog, loc: int, value: float) -> None:
        if prog is None or loc < 0:
            log.debug("uniform 位置无效（float）: %s", loc)
            return
        try:
            v = float(value)
            if not math.isfinite(v):
                v = 0.0
            else:
                v = max(-1e20, min(1e20, v))
            # 优先走单义重载 setUniformValue1f，避开 PySide6 6.12 通用重载把极大/负数误判成 uint32 溢出
            if hasattr(prog, "setUniformValue1f"):
                prog.setUniformValue1f(int(loc), v)
            else:
                prog.setUniformValue(int(loc), v)
        except Exception as exc:                   # noqa: BLE001
            log.debug("uniform f 上传失败: %s", exc)

    def _set_i(self, prog, loc: int, value: int) -> None:
        if prog is None or loc < 0:
            log.debug("uniform 位置无效（int）: %s", loc)
            return
        try:
            prog.setUniformValue(loc, int(value))
        except Exception as exc:                   # noqa: BLE001
            log.debug("uniform i 上传失败: %s", exc)

    def _set_m4(self, prog, loc: int, value: QtGui.QMatrix4x4) -> None:
        if prog is None or loc < 0:
            return
        try:
            prog.setUniformValue(loc, value)
        except Exception as exc:                   # noqa: BLE001
            log.debug("uniform mat4 上传失败: %s", exc)

    def _set_v4(self, prog, loc: int, value: QtGui.QVector4D) -> None:
        if prog is None or loc < 0:
            return
        try:
            prog.setUniformValue(loc, value)
        except Exception as exc:                   # noqa: BLE001
            log.debug("uniform vec4 上传失败: %s", exc)

    def _make_program(self, vs: str, fs: str) -> "QtOpenGL.QOpenGLShaderProgram":
        prog = QtOpenGL.QOpenGLShaderProgram(self)
        if not prog.addShaderFromSourceCode(QtOpenGL.QOpenGLShader.ShaderTypeBit.Vertex, vs):
            raise RuntimeError(f"顶点着色器编译失败: {prog.log()}")
        if not prog.addShaderFromSourceCode(QtOpenGL.QOpenGLShader.ShaderTypeBit.Fragment, fs):
            raise RuntimeError(f"片元着色器编译失败: {prog.log()}")
        if not prog.link():
            raise RuntimeError(f"着色器链接失败: {prog.log()}")
        return prog

    def _init_batches(self) -> None:
        assert self._fn is not None and self._prog_color is not None \
            and self._prog_tex is not None
        self._b_ground = _TexBatch(self._fn, self._prog_tex, GL.TRIANGLES, stride=5)
        self._b_ground_far = _TexBatch(self._fn, self._prog_tex, GL.TRIANGLES, stride=5)
        self._b_grid = _Batch(self._fn, self._prog_color, GL.LINES)
        self._b_proj = _Batch(self._fn, self._prog_color, GL.LINES)
        self._b_drops = _Batch(self._fn, self._prog_color, GL.LINES)
        self._b_events = _Batch(self._fn, self._prog_color, GL.LINES)
        self._b_axes = _Batch(self._fn, self._prog_color, GL.LINES)
        self._b_radar = _Batch(self._fn, self._prog_color, GL.LINE_STRIP)
        self._b_radar_ties = _Batch(self._fn, self._prog_color, GL.LINES)
        self._b_penetration = _Batch(self._fn, self._prog_color, GL.LINES)
        self._b_waypoints = _Batch(self._fn, self._prog_color, GL.LINES)
        self._b_home = _Batch(self._fn, self._prog_color, GL.LINES)
        self._b_ruler = _Batch(self._fn, self._prog_color, GL.LINES)
        self._b_sky = _Batch(self._fn, self._prog_color, GL.TRIANGLES)
        self._batches.extend([self._b_ground, self._b_ground_far, self._b_grid, self._b_proj,
                              self._b_drops, self._b_events, self._b_axes,
                              self._b_radar, self._b_radar_ties, self._b_penetration,
                              self._b_waypoints, self._b_home, self._b_ruler,
                              self._b_sky])
        self._b_axes.upload(self._axis_vertices(), GL.LINES)
        self._upload_dynamic()

    def _axis_vertices(self) -> np.ndarray:
        segs = np.array([[[0, 0, 0], [1.6, 0, 0]],
                         [[0, 0, 0], [0, 1.6, 0]],
                         [[0, 0, 0], [0, 0, 1.2]]], dtype=np.float64)
        cols = np.array([[[1.0, 0.30, 0.28, 1.0], [1.0, 0.30, 0.28, 1.0]],
                         [[0.35, 1.0, 0.45, 1.0], [0.35, 1.0, 0.45, 1.0]],
                         [[0.35, 0.65, 1.0, 1.0], [0.35, 0.65, 1.0, 1.0]]],
                        dtype=np.float64)
        return _arr(segs.reshape(-1, 3), cols.reshape(-1, 4))

    def _model_batches(self, model_id: str) -> tuple[Optional[_Batch], Optional[_Batch]]:
        if not self._gl_ok or self._fn is None or self._prog_color is None:
            return None, None
        if model_id in self._b_model_tris:
            return self._b_model_tris[model_id], self._b_model_lines[model_id]
        mesh = m3.build_mesh(model_id)
        tris: list[np.ndarray] = []
        tric: list[np.ndarray] = []
        lines: list[np.ndarray] = []
        linec: list[np.ndarray] = []
        for part in mesh.parts:
            if part.tris.size:
                tris.append(part.tris.reshape(-1, 3))
                tric.append(np.tile(np.asarray(part.color, dtype=np.float64),
                                    (part.tris.reshape(-1, 3).shape[0], 1)))
            if part.lines.size:
                lines.append(part.lines.reshape(-1, 3))
                linec.append(np.tile(np.asarray(part.color, dtype=np.float64),
                                     (part.lines.reshape(-1, 3).shape[0], 1)))
        bt = _Batch(self._fn, self._prog_color, GL.TRIANGLES)
        bl = _Batch(self._fn, self._prog_color, GL.LINES)
        bt.upload(_arr(np.concatenate(tris) if tris else None,
                       np.concatenate(tric) if tric else None), GL.TRIANGLES)
        bl.upload(_arr(np.concatenate(lines) if lines else None,
                       np.concatenate(linec) if linec else None), GL.LINES)
        self._batches.extend([bt, bl])
        self._b_model_tris[model_id] = bt
        self._b_model_lines[model_id] = bl
        return bt, bl

    def _make_gl_texture(self, image: QtGui.QImage,
                         prev: Optional[QtOpenGL.QOpenGLTexture]
                         ) -> Optional[QtOpenGL.QOpenGLTexture]:
        try:
            img = image.convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
            if prev is not None:
                prev.destroy()
            tex = QtOpenGL.QOpenGLTexture(img)
            tex.setMinificationFilter(
                QtOpenGL.QOpenGLTexture.Filter.LinearMipMapLinear)
            tex.setMagnificationFilter(QtOpenGL.QOpenGLTexture.Filter.Linear)
            tex.setWrapMode(QtOpenGL.QOpenGLTexture.WrapMode.ClampToEdge)
            tex.generateMipMaps()
            return tex
        except Exception as exc:                       # pragma: no cover
            log.debug("3D 地面纹理上传失败: %s", exc)
            return None

    def _upload_ground_texture(self) -> None:
        if not self._gl_ok or self._ground_image is None:
            return
        self._tex = self._make_gl_texture(self._ground_image, self._tex)
        self._tex_dirty = False

    def _upload_far_ground_texture(self) -> None:
        if not self._gl_ok or self._ground_far_image is None:
            return
        self._tex_far = self._make_gl_texture(self._ground_far_image, self._tex_far)
        self._tex_far_dirty = False

    def _rebuild_static(self) -> None:
        """重建与数据/选项相关、但不需要每帧重算的批次。"""
        if not self._gl_ok:
            return
        try:
            with self._gl_context() as ok:
                if not ok:
                    return
                self._prepare_ground()
                if self._mode == MODE_LOCAL:
                    self._build_local_grid()
                elif self._b_grid is not None:
                    self._b_grid.upload(None)
                self._rebuild_tracks()
                self._rebuild_events()
                self._rebuild_radar()
                self._rebuild_waypoints()
                self._rebuild_ruler()
                self._upload_dynamic()
        except Exception as exc:                       # noqa: BLE001
            log.debug("3D 场景重建失败: %s", exc, exc_info=True)

    def _apply_color_uniforms(self, prog) -> None:
        """每帧统一上传时间裁剪/选区 uniform（不再重建轨迹 VBO）。"""
        trail = bool(self._opts.get("map3d_trail_mode"))
        clip = 2 if trail else (1 if self._follow_time else 0)
        tnow = float(self._playhead if self._follow_time and math.isfinite(self._playhead)
                     else self._time)
        if not math.isfinite(tnow):
            tnow = 0.0
        self._set_i(prog, self._u_col_clip, clip)
        self._set_f(prog, self._u_col_tnow, tnow)
        self._set_f(prog, self._u_col_trail,
                    float(self._opts.get("map3d_trail_sec") or 15.0))
        self._set_f(prog, self._u_col_past, 0.25)
        s0, s1 = self._selection
        if math.isfinite(s0) and math.isfinite(s1) and s0 <= s1:
            self._set_f(prog, self._u_col_sel0, s0)
            self._set_f(prog, self._u_col_sel1, s1)
        else:
            # u_sel_start > u_sel_end → 着色器判定“无选区”，不压暗任何点
            self._set_f(prog, self._u_col_sel0, 1.0)
            self._set_f(prog, self._u_col_sel1, -1.0)

    def paintGL(self) -> None:                             # noqa: N802
        if not self._gl_ok or self._fn is None:
            return
        self._in_gl = True
        try:
            fn = self._fn
            dpr = max(1.0, float(self.devicePixelRatioF()))
            w = max(1, int(self.width() * dpr))
            h = max(1, int(self.height() * dpr))
            fn.glViewport(0, 0, w, h)
            fn.glClearColor(0.075, 0.094, 0.11, 1.0)
            fn.glClear(GL.COLOR_BUFFER_BIT | GL.DEPTH_BUFFER_BIT)

            scene_r = max(self._extent() * 2.0, float(self._ground_radius_m))
            fm = gm.FrameMatrices().update(self._cam, self.width(), self.height(),
                                           scene_radius=scene_r)
            # 天空/地平线渐变：关深度、关深度写入，先画背景
            if self._prog_sky is not None and self._b_sky is not None:
                fn.glDisable(GL.DEPTH_TEST)
                fn.glDepthMask(False)
                sky = self._prog_sky
                sky.bind()
                self._set_v4(sky, self._u_sky_top, QtGui.QVector4D(0.055, 0.082, 0.115, 1.0))
                self._set_v4(sky, self._u_sky_bottom, QtGui.QVector4D(0.16, 0.19, 0.22, 1.0))
                self._b_sky._vao.bind()
                fn.glDrawArrays(GL.TRIANGLES, 0, 3)
                self._b_sky._vao.release()
                sky.release()
                fn.glDepthMask(True)
                fn.glEnable(GL.DEPTH_TEST)

            fn.glEnable(GL.DEPTH_TEST)
            fn.glDepthFunc(GL.LEQUAL)
            fn.glEnable(GL.BLEND)
            fn.glBlendFunc(GL.SRC_ALPHA, GL.ONE_MINUS_SRC_ALPHA)
            fn.glEnable(GL.PROGRAM_POINT_SIZE)
            m4 = self._qmat(fm.PV)

            # 地面（先画远景地形全貌，再叠加近景高清；DEM 网格用 polygon offset 防 Z-fighting）
            if self._mode == MODE_GEODETIC and (
                self._ground_far_image is not None or self._ground_image is not None
            ):
                if self._ground_far_image is not None and (
                    self._tex_far_dirty or self._tex_far is None
                ):
                    self._upload_far_ground_texture()
                if self._ground_image is not None and (
                    self._tex_dirty or self._tex is None
                ):
                    self._upload_ground_texture()
                prog = self._prog_tex
                if prog is not None:
                    prog.bind()
                    self._set_m4(prog, self._u_tex_mvp, m4)
                    self._set_i(prog, self._u_tex_tex, 0)
                    self._set_v4(prog, self._u_tex_tint,
                                 QtGui.QVector4D(1.0, 1.0, 1.0, 1.0))
                    fn.glEnable(GL.POLYGON_OFFSET_FILL)
                    if self._tex_far is not None and self._b_ground_far is not None \
                            and self._b_ground_far.count:
                        self._set_v4(prog, self._u_tex_bg,
                                     QtGui.QVector4D(0.0, 0.0, 0.0, 0.0))
                        self._set_f(prog, self._u_tex_edge, 0.14)
                        fn.glPolygonOffset(2.5, 2.5)
                        self._tex_far.bind(0)
                        self._b_ground_far.draw()
                        self._tex_far.release(0)
                        # 清空深度缓冲再画近景高清层：远景色彩完整保留，同时彻底杜绝粗网格 DEM 穿出近景
                        if self._tex is not None and self._b_ground is not None \
                                and self._b_ground.count:
                            fn.glClear(GL.DEPTH_BUFFER_BIT)
                    if self._tex is not None and self._b_ground is not None \
                            and self._b_ground.count:
                        self._set_v4(prog, self._u_tex_bg,
                                     QtGui.QVector4D(0.0, 0.0, 0.0, 0.0))
                        self._set_f(prog, self._u_tex_edge,
                                    0.08 if self._tex_far is not None else 0.12)
                        fn.glPolygonOffset(1.0, 1.0)
                        self._tex.bind(0)
                        self._b_ground.draw()
                        self._tex.release(0)
                    fn.glDisable(GL.POLYGON_OFFSET_FILL)
                    prog.release()
            elif self._b_grid is not None:
                prog = self._prog_color
                if prog is not None:
                    prog.bind()
                    self._set_m4(prog, self._u_col_mvp, m4)
                    self._set_f(prog, self._u_col_point, 1.0)
                    self._apply_color_uniforms(prog)
                    self._b_grid.draw()
                    prog.release()

            prog = self._prog_color
            if prog is None:
                return
            # 预先确保机体批次已上传（_Batch.upload 内部会 release 着色器，不能在 prog.bind() 期间调）
            p = self._current_point()
            bt, bl = self._model_batches(self._model_id) if p is not None else (None, None)
            prog.bind()
            self._set_m4(prog, self._u_col_mvp, m4)
            self._set_f(prog, self._u_col_point, 1.0)
            self._apply_color_uniforms(prog)
            for b in self._b_tracks:
                b.draw()
            # 航点/Home/标尺/事件/机体没有时间属性：关闭裁剪与选区，避免被当成
            # a_t=0 的轨迹点而变暗或隐藏。
            self._set_i(prog, self._u_col_clip, 0)
            self._set_f(prog, self._u_col_sel0, 1.0)
            self._set_f(prog, self._u_col_sel1, -1.0)
            if self._b_waypoints is not None:
                self._b_waypoints.draw()
            if self._b_home is not None:
                self._b_home.draw()
            if self._b_ruler is not None:
                self._b_ruler.draw()
            if self._b_events is not None:
                self._b_events.draw()

            # 机体（含姿态）+ 机体轴 + 游标
            if p is not None:
                roll, pitch, yaw = self._current_attitude()
                size = gm.model_world_scale(
                    str(self._opts.get("map3d_model_size_mode") or "fixed_px"),
                    float(self._opts.get("map3d_model_scale") or 1.0),
                    float(self._cam.distance), self._cam.fov,
                    max(1, self.height()), pixel_radius=26.0)
                model_m = gm.model_matrix(p, roll, pitch, yaw, size)
                mm = self._qmat(fm.mvp(model_m))
                if bt is not None and bl is not None:
                    self._set_m4(prog, self._u_col_mvp, mm)
                    bt.draw()
                    bl.draw()
                if bool(self._opts.get("map3d_body_axes")) and self._b_axes is not None:
                    self._set_m4(prog, self._u_col_mvp, mm)
                    self._b_axes.draw()
                if self._b_cursor is not None:
                    self._set_m4(prog, self._u_col_mvp,
                                 self._qmat(fm.mvp(gm.translation(*p))))
                    self._set_f(prog, self._u_col_point, 11.0 * dpr)
                    self._b_cursor.draw()
                    self._set_f(prog, self._u_col_point, 1.0 * dpr)

            # 半透明 Pass：帘幕、垂线、地面投影、雷达、速度；不写深度
            self._set_m4(prog, self._u_col_mvp, m4)   # 恢复世界矩阵（机体/游标用的是 mm）
            self._set_f(prog, self._u_col_point, 1.0 * dpr)
            self._apply_color_uniforms(prog)          # 帘幕/投影/垂线/穿地自带 a_t
            fn.glDepthMask(False)
            for b in self._b_curtains:
                b.draw()
            if self._b_proj is not None:
                self._b_proj.draw()
            if self._b_drops is not None:
                self._b_drops.draw()
            if self._b_penetration is not None:
                self._b_penetration.draw()
            # 雷达/速度没有 a_t：保持常亮，不受选区和跟随裁剪影响。
            self._set_i(prog, self._u_col_clip, 0)
            self._set_f(prog, self._u_col_sel0, 1.0)
            self._set_f(prog, self._u_col_sel1, -1.0)
            if self._b_radar is not None:
                self._b_radar.draw()
            if self._b_radar_ties is not None:
                self._b_radar_ties.draw()
            if self._b_speed is not None and self._b_speed.count:
                self._set_f(prog, self._u_col_point, 7.0 * dpr)
                self._b_speed.draw()
                self._set_f(prog, self._u_col_point, 1.0 * dpr)
            fn.glDepthMask(True)
            prog.release()
        except Exception as exc:                       # noqa: BLE001 绘制失败只降级一次
            log.warning("3D 绘制失败，停用 3D：%s", exc)
            self._fail(f"3D 绘制失败：{exc}")
        finally:
            self._in_gl = False

    def paintEvent(self, ev: QtGui.QPaintEvent) -> None:    # noqa: N802
        if not self._gl_ok:
            p = QtGui.QPainter(self)
            try:
                p.fillRect(self.rect(), QtGui.QColor("#1e242a"))
                p.setPen(QtGui.QColor("#ffd166"))
                p.drawText(self.rect().adjusted(24, 24, -24, -24),
                           QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignTop
                           | QtCore.Qt.TextFlag.TextWordWrap,
                           "3D 视图不可用\n" + (self._gl_reason or "正在检测 OpenGL…"))
            finally:
                p.end()
            return
        super().paintEvent(ev)

    @staticmethod
    def _qmat(m: np.ndarray) -> QtGui.QMatrix4x4:
        a = np.asarray(m, dtype=np.float64).reshape(16)
        return QtGui.QMatrix4x4(*[float(x) for x in a])

    def resizeGL(self, w: int, h: int) -> None:             # noqa: N802
        self._hud.setGeometry(0, self._toolbar.height(), max(1, self.width()),
                              max(1, self.height() - self._toolbar.height()))
        self._hud.raise_()

    def resizeEvent(self, ev: QtGui.QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(ev)
        self._hud.setGeometry(0, self._toolbar.height(), max(1, self.width()),
                              max(1, self.height() - self._toolbar.height()))
        self._hud.raise_()
        self._update_hud()

    # ================================================================ 交互
    def _pick(self, pos: QtCore.QPoint) -> Optional[float]:
        """事件钉子优先，其次轨迹点；命中返回时刻。"""
        mvp = self._cam.mvp(self.width(), self.height())
        if self._event_pos.size:
            screen, _depth, w = gm.project(mvp, self._event_pos, self.width(), self.height())
            d = np.hypot(screen[:, 0] - pos.x(), screen[:, 1] - pos.y())
            d = np.where(w > 0, d, np.inf)
            i = int(np.argmin(d))
            if float(d[i]) <= self.CLICK_RADIUS_PX:
                return float(self._event_t[i])
        best_t, best_d = None, self.CLICK_RADIUS_PX
        for tr in self._visible_tracks():
            if tr.t.size < 2:
                continue
            pts = np.stack([tr.e, tr.n, tr.u], axis=1)
            screen, _depth, w = gm.project(mvp, pts, self.width(), self.height())
            d = np.hypot(screen[:, 0] - pos.x(), screen[:, 1] - pos.y())
            d = np.where(w > 0, d, np.inf)
            i = int(np.argmin(d))
            if float(d[i]) < best_d:
                best_d = float(d[i])
                best_t = float(tr.t[i])
        return best_t

    def mousePressEvent(self, ev: QtGui.QMouseEvent) -> None:    # noqa: N802
        self._cam_fly.stop()
        self.setFocus(QtCore.Qt.FocusReason.MouseFocusReason)
        self._drag_last = ev.position().toPoint()
        self._drag_moved = 0
        self._drag_button = ev.button()
        if ev.button() == QtCore.Qt.MouseButton.LeftButton:
            self._drag_mode = 1
        elif ev.button() in (QtCore.Qt.MouseButton.RightButton,
                             QtCore.Qt.MouseButton.MiddleButton):
            self._drag_mode = 2
        else:
            self._drag_mode = 0
        ev.accept()

    def mouseMoveEvent(self, ev: QtGui.QMouseEvent) -> None:     # noqa: N802
        pos = ev.position().toPoint()
        dx = pos.x() - self._drag_last.x()
        dy = pos.y() - self._drag_last.y()
        if self._drag_mode:
            self._drag_moved += abs(dx) + abs(dy)
            if self._drag_mode == 1:
                self._cam.orbit(-dx * 0.35, dy * 0.30)
            else:
                self._cam.pan_pixels(dx, dy, self.width(), self.height())
            self._drag_last = pos
            self._upload_dynamic()
            self._update_hud()
            self.update()
        elif self._hover_timer.elapsed() > 120:
            self._hover_timer.restart()
            self._show_hover(pos)
        ev.accept()

    def _show_hover(self, pos: QtCore.QPoint) -> None:
        """鼠标 10 px 内命中轨迹 → 紧凑信息气泡（t/高度/速度/模式）。"""
        try:
            mvp = self._cam.mvp(self.width(), self.height())
            best = None
            for tr in self._visible_tracks():
                if tr.t.size < 2:
                    continue
                pts = np.stack([tr.e, tr.n, tr.u], axis=1)
                screen, _d, w = gm.project(mvp, pts, self.width(), self.height())
                d = np.hypot(screen[:, 0] - pos.x(), screen[:, 1] - pos.y())
                d = np.where(w > 0, d, np.inf)
                i = int(np.argmin(d))
                if float(d[i]) <= 10.0 and (best is None or d[i] < best[0]):
                    best = (float(d[i]), tr, i)
            if best is None:
                QtWidgets.QToolTip.hideText()
                return
            _d, tr, i = best
            mode = tr.mode_name[i] if i < len(tr.mode_name) else ""
            spd = tr.speed[i] if i < tr.speed.size else float("nan")
            lines = [f"t = {float(tr.t[i]):.2f} s",
                     f"高度 {float(tr.u[i]):.1f} m",
                     f"速度 {spd:.1f} m/s" if math.isfinite(float(spd)) else "速度 --"]
            if mode:
                lines.append(f"模式 {mode}")
            QtWidgets.QToolTip.showText(QtGui.QCursor.pos(), "\n".join(lines), self)
        except Exception:                              # noqa: BLE001
            log.debug("3D 悬停提示失败", exc_info=True)

    def mouseReleaseEvent(self, ev: QtGui.QMouseEvent) -> None:  # noqa: N802
        if self._drag_mode == 1 and self._drag_moved <= 3:
            t = self._pick(ev.position().toPoint())
            if t is not None:
                self._time = float(t)
                self.timeChanged.emit(float(t))
                self._apply_camera_to_time()
                self._upload_dynamic()
                self._update_hud()
                self.update()
        self._drag_mode = 0
        self._drag_button = QtCore.Qt.MouseButton.NoButton
        ev.accept()

    def wheelEvent(self, ev: QtGui.QWheelEvent) -> None:         # noqa: N802
        self._cam_fly.stop()
        steps = ev.angleDelta().y() / 120.0
        if abs(steps) > 1e-6:
            self._cam.zoom(steps)
            self._upload_dynamic()
            self._update_hud()
            self.update()
        ev.accept()

    def mouseDoubleClickEvent(self, ev: QtGui.QMouseEvent) -> None:   # noqa: N802
        mode = str(self._opts.get("map3d_camera") or "orbit")
        self._set_option("map3d_camera", "follow" if mode == "orbit" else "orbit")
        ev.accept()

    def keyPressEvent(self, ev: QtGui.QKeyEvent) -> None:        # noqa: N802
        k = ev.key()
        handled = True
        if k in (QtCore.Qt.Key.Key_Plus, QtCore.Qt.Key.Key_Equal):
            self._cam.zoom(+1.0)
        elif k in (QtCore.Qt.Key.Key_Minus, QtCore.Qt.Key.Key_Underscore):
            self._cam.zoom(-1.0)
        elif k == QtCore.Qt.Key.Key_F:
            self.fit_view(animate=True)
            ev.accept()
            return
        elif k == QtCore.Qt.Key.Key_1:
            self._preset("top")
            ev.accept()
            return
        elif k == QtCore.Qt.Key.Key_2:
            self._preset("east")
            ev.accept()
            return
        elif k == QtCore.Qt.Key.Key_3:
            self._preset("north")
            ev.accept()
            return
        elif k == QtCore.Qt.Key.Key_4:
            self._preset("iso")
            ev.accept()
            return
        elif k == QtCore.Qt.Key.Key_Home and self._tracks:
            self.set_time(float(self._tracks[0].t[0]))
            self.timeChanged.emit(float(self._time))
        elif k == QtCore.Qt.Key.Key_End and self._tracks:
            self.set_time(float(self._tracks[0].t[-1]))
            self.timeChanged.emit(float(self._time))
        else:
            handled = False
            super().keyPressEvent(ev)
        if handled:
            self._update_hud()
            self.update()
            ev.accept()

    # ================================================================ 工具栏 / HUD
    def _build_toolbar(self) -> QtWidgets.QWidget:
        bar = QtWidgets.QWidget(self)
        bar.setStyleSheet("background: rgba(18,22,26,225); color:#c9d4db; font-size:11px;")
        lay = QtWidgets.QHBoxLayout(bar)
        lay.setContentsMargins(8, 3, 8, 3)
        lay.setSpacing(6)

        lay.addWidget(QtWidgets.QLabel("机型"))
        self._cb_model = QtWidgets.QComboBox()
        self._cb_model.addItem("自动（按日志参数）", "auto")
        for mid, label in m3.MODEL_CHOICES:
            self._cb_model.addItem(label, mid)
        self._cb_model.setMaxVisibleItems(12)
        self._cb_model.setToolTip("自动：按 FRAME_CLASS / FRAME_TYPE / Q_ENABLE 等参数识别\n"
                                  "手动：强制使用指定机型（不影响日志数据）")
        self._cb_model.currentIndexChanged.connect(
            lambda _i: self._set_option("map3d_model", self._cb_model.currentData()))
        lay.addWidget(self._cb_model)

        lay.addWidget(QtWidgets.QLabel("着色"))
        self._cb_color = QtWidgets.QComboBox()
        for val, txt in (("track", "按轨迹"), ("alt", "按高度"), ("speed", "按速度"),
                         ("mode", "按模式"), ("climb", "爬升率"),
                         ("vibe", "振动"), ("batt", "电压")):
            self._cb_color.addItem(txt, val)
        self._cb_color.currentIndexChanged.connect(
            lambda _i: self._set_option("map3d_color", self._cb_color.currentData()))
        lay.addWidget(self._cb_color)

        lay.addWidget(QtWidgets.QLabel("相机"))
        self._cb_cam = QtWidgets.QComboBox()
        for val, txt in (("orbit", "自由轨道"), ("follow", "跟随"), ("chase", "机尾追踪")):
            self._cb_cam.addItem(txt, val)
        self._cb_cam.currentIndexChanged.connect(
            lambda _i: self._set_option("map3d_camera", self._cb_cam.currentData()))
        lay.addWidget(self._cb_cam)

        for txt, preset, tip in (("俯", "top", "俯视（北朝上）"),
                                 ("东", "east", "东向侧视"),
                                 ("北", "north", "北向侧视"),
                                 ("等轴", "iso", "等轴测")):
            b = QtWidgets.QToolButton()
            b.setText(txt)
            b.setToolTip(tip)
            b.setAutoRaise(True)
            b.clicked.connect(lambda _c=False, p=preset: self._preset(p))
            lay.addWidget(b)

        self._chk_drop = QtWidgets.QCheckBox("垂线")
        self._chk_drop.setToolTip("从每条轨迹向地面画高度垂线，强化低空离地高度感知")
        self._chk_drop.toggled.connect(lambda v: self._set_option("map3d_drop_lines", bool(v)))
        lay.addWidget(self._chk_drop)

        self._chk_axes = QtWidgets.QCheckBox("机体轴")
        self._chk_axes.setToolTip("红=右翼、绿=机头、蓝=机顶")
        self._chk_axes.toggled.connect(lambda v: self._set_option("map3d_body_axes", bool(v)))
        lay.addWidget(self._chk_axes)

        self._chk_terrain = QtWidgets.QCheckBox("地形")
        self._chk_terrain.setToolTip("DEM 真实地形（Terrarium 高程瓦片）\n"
                                    "离线/超时自动退回平面影像，不阻塞界面")
        self._chk_terrain.toggled.connect(
            lambda v: self._set_option("map3d_terrain", bool(v)))
        lay.addWidget(self._chk_terrain)

        self._chk_rfnd = QtWidgets.QCheckBox("RFND 剖面")
        self._chk_rfnd.setToolTip("叠加机载定高雷达/RFND 反推的真实地面剖面\n"
                                 "（u - dist），用来判断贴地飞行与障碍物")
        self._chk_rfnd.toggled.connect(
            lambda v: self._set_option("map3d_rfnd_profile", bool(v)))
        lay.addWidget(self._chk_rfnd)

        self._chk_curtain = QtWidgets.QCheckBox("帘幕")
        self._chk_curtain.setToolTip("半透明高度帘幕（轨迹到地形）")
        self._chk_curtain.toggled.connect(lambda v: self._set_option("map3d_curtain", bool(v)))
        lay.addWidget(self._chk_curtain)
        self._chk_trail = QtWidgets.QCheckBox("彗尾")
        self._chk_trail.setToolTip("彗尾回放：只亮最近 N 秒，其余半透明")
        self._chk_trail.toggled.connect(lambda v: self._set_option("map3d_trail_mode", bool(v)))
        lay.addWidget(self._chk_trail)
        self._chk_wp = QtWidgets.QCheckBox("航线")
        self._chk_wp.setToolTip("显示规划航线（CMD）与 Home 标记")
        self._chk_wp.toggled.connect(
            lambda v: self._set_option("map3d_show_waypoints", bool(v)))
        lay.addWidget(self._chk_wp)

        btn_shot = QtWidgets.QToolButton(bar)
        btn_shot.setText("截图")
        btn_shot.setToolTip("保存当前 3D 视图为 PNG")
        btn_shot.clicked.connect(lambda _c=False: self._export_screenshot())
        lay.addWidget(btn_shot)
        btn_kmz = QtWidgets.QToolButton(bar)
        btn_kmz.setText("KMZ")
        btn_kmz.setToolTip("导出 KMZ（Google Earth / 奥维互动地图）")
        btn_kmz.clicked.connect(lambda _c=False: self._export_kmz())
        lay.addWidget(btn_kmz)

        lay.addStretch(1)
        return bar

    def _preset(self, name: str) -> None:
        probe = gm.OrbitCamera(
            target=list(self._cam.target),
            distance=self._cam.distance,
            yaw=self._cam.yaw,
            pitch=self._cam.pitch,
        )
        probe.preset(name)
        self._cam_fly.fly(
            self._cam,
            yaw=probe.yaw,
            pitch=probe.pitch,
            distance=probe.distance,
            target=probe.target,
            on_step=self._on_cam_anim_step,
            duration_ms=300,
        )
        self.cameraChanged.emit(name)

    def _sync_toolbar(self) -> None:
        pairs = ((self._cb_model, "map3d_model"), (self._cb_color, "map3d_color"),
                 (self._cb_cam, "map3d_camera"))
        for cb, key in pairs:
            idx = cb.findData(str(self._opts.get(key)))
            if idx >= 0 and idx != cb.currentIndex():
                cb.blockSignals(True)
                cb.setCurrentIndex(idx)
                cb.blockSignals(False)
        for chk, key in ((self._chk_drop, "map3d_drop_lines"),
                         (self._chk_axes, "map3d_body_axes"),
                         (self._chk_terrain, "map3d_terrain"),
                         (self._chk_rfnd, "map3d_rfnd_profile"),
                         (self._chk_curtain, "map3d_curtain"),
                         (self._chk_trail, "map3d_trail_mode"),
                         (self._chk_wp, "map3d_show_waypoints")):
            val = bool(self._opts.get(key))
            if chk.isChecked() != val:
                chk.blockSignals(True)
                chk.setChecked(val)
                chk.blockSignals(False)

    def _export_screenshot(self) -> None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "保存 3D 截图", "3d_view.png", "PNG 图片 (*.png)")
        if path:
            self.export_png(path)

    def _export_kmz(self) -> None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "导出 KMZ", "track3d.kmz", "KMZ 文件 (*.kmz);;KML 文件 (*.kml)")
        if not path:
            return
        try:
            from ._export3d import export_kml, export_kmz
            tracks = [dict(item) for item in self._entries if item.get("tr") is not None]
            fn = export_kml if path.lower().endswith(".kml") else export_kmz
            fn(path, tracks, waypoints=self._waypoints, events=self._events)
            log.info("3D 导出完成: %s", path)
        except Exception:                          # noqa: BLE001 导出失败不崩视图
            log.exception("3D 导出失败")

    def _toggle_hud(self) -> None:
        self._hud_collapsed = not self._hud_collapsed
        self._hud.set_collapsed(self._hud_collapsed)
        self._hud_btn.setText("▸" if self._hud_collapsed else "▾")
        self._update_hud()

    def _update_hud(self) -> None:
        try:
            mode_txt = {MODE_GEODETIC: "地理模式（WGS-84 / 影像地面）",
                        MODE_LOCAL: "本地 ENU（无 GPS · 米制网格）",
                        MODE_EMPTY: "无位置数据"}.get(self._mode, self._mode)
            color_txt = {"track": "按轨迹配色", "alt": "按高度着色",
                         "speed": "按速度着色", "mode": "按飞行模式",
                         "climb": "按爬升率", "vibe": "按振动",
                         "batt": "按电压"}.get(str(self._opts.get("map3d_color")), "")
            cam_txt = {"orbit": "自由轨道", "follow": "跟随",
                       "chase": "机尾追踪"}.get(str(self._opts.get("map3d_camera")), "")
            lines = [f"3D · {mode_txt}",
                     f"轨迹 {len(self._visible_tracks())} 条 · {color_txt} · 相机 {cam_txt}"]
            roll, pitch, yaw, att_src = self._current_attitude_detail()
            if att_src == "飞控":
                lines.append(
                    f"机身：航向 {int(round(yaw)) % 360}°（飞控）"
                    f" · 俯仰 {pitch:+.1f}° · 横滚 {roll:+.1f}°")
            elif att_src == "地迹":
                lines.append(f"机身：航向 {int(round(yaw)) % 360}°（地迹）")
            if self._mode == MODE_GEODETIC:
                datum = str(getattr(self._src, "datum", "WGS84"))
                lines.append(f"底图：{self._src.name}（{datum}）")
                lines.append(self._dem_status_text())
                if datum.upper() in ("GCJ02", "GCJ"):
                    lines.append("对齐：高德 GCJ-02 底图已按角点反算；DEM 为 WGS-84")
            if self._color_note:
                lines.append(self._color_note)
            if bool(self._opts.get("map3d_rfnd_profile")) and self._radar_t.size:
                lines.append(f"雷达地面：{self._radar_label or 'RFND/TERR'}"
                             f"（{self._radar_t.size} 点）")
            warning = ""
            if self._penetration_count > 0 and self._terrain_on():
                warning = (f"部分轨迹低于地形（{self._penetration_count} 点），"
                           "可调整贴地锚定或 Z 偏移")
            legend = [(tr.label or tr.key, tr.color.name())
                      for tr in self._visible_tracks()[:4]]
            legend += [("地面投影", "#6b7b88")]
            if self._radar_t.size:
                legend.append(("RFND/TERR 地面", "#ff8a2a"))
            if self._waypoints:
                legend.append(("规划航线", "#ffd166"))
            h = max(1, self._hud.height())
            mpp = gm.world_per_pixel(self._cam.distance, self._cam.fov, h)
            wp_labels: list[tuple[float, float, int]] = []
            if self._waypoints and bool(self._opts.get("map3d_show_waypoints")):
                la0, lo0 = self._origin
                if math.isfinite(la0) and math.isfinite(lo0):
                    mvp = self._cam.mvp(self.width(), self.height())
                    for i, wp in enumerate(self._waypoints):
                        try:
                            e, n = tm.enu_from_lonlat(float(wp["lat"]), float(wp["lon"]),
                                                      (la0, lo0))
                        except (KeyError, TypeError, ValueError):
                            continue
                        z = wp.get("alt")
                        z = float(z) if z is not None else 0.0
                        sp, _d, ww = gm.project(mvp, np.array([[e, n, z]]),
                                                self.width(), self.height())
                        if float(ww[0]) > 0:
                            wp_labels.append((float(sp[0, 0]),
                                              float(sp[0, 1]) - float(self._toolbar.height()),
                                              int(wp.get("seq") or (i + 1))))
            self._hud.set_info(
                lines, mpp=mpp, color_title=f"着色：{color_txt}",
                color_min=self._color_range[0], color_max=self._color_range[1],
                legend=legend, yaw=self._cam.yaw, pitch=self._cam.pitch,
                warning=warning, waypoint_labels=wp_labels)
            if hasattr(self, "_hud_btn"):
                vis_lines = lines[:1] if self._hud_collapsed else lines
                fm = QtGui.QFontMetrics(self._hud.font())
                wmax = max((fm.horizontalAdvance(s) for s in vis_lines), default=80)
                box_right = 10 + wmax + 8 * 2 + 22
                bx = max(12, min(self.width() - 28, int(box_right) - 20))
                self._hud_btn.move(bx, self._toolbar.height() + 10)
                self._hud_btn.raise_()
        except Exception:                              # noqa: BLE001 HUD 不能拖垮视图
            log.debug("3D HUD 更新失败", exc_info=True)

    # ================================================================ 生命周期
    def closeEvent(self, ev: QtGui.QCloseEvent) -> None:           # noqa: N802
        self._ph_timer.stop()
        try:
            self._dem.shutdown()
        except Exception:                              # noqa: BLE001
            pass
        try:
            if self._owns_tiles:
                self._tiles.shutdown()
        except Exception:                              # noqa: BLE001
            pass
        try:
            self.makeCurrent()
            for b in self._batches:
                b.destroy()
            self._batches.clear()
            if self._tex is not None:
                self._tex.destroy()
                self._tex = None
            if self._tex_far is not None:
                self._tex_far.destroy()
                self._tex_far = None
            self.doneCurrent()
        except Exception:                              # noqa: BLE001 析构阶段不允许抛
            pass
        self._gl_ok = False
        super().closeEvent(ev)


__all__ = ["TrackMap3DView", "MODE_EMPTY", "MODE_GEODETIC", "MODE_LOCAL",
           "DEFAULT_OPTIONS", "CAMERA_MODES", "COLOR_MODES"]
