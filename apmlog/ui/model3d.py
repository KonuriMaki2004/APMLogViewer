# -*- coding: utf-8 -*-
"""model3d —— 程序化 3D 机型网格 + 按日志参数自动识别机型。

为什么不用外部模型文件：本项目禁止新增依赖、打包是 onedir 绿色包，程序化生成的
网格零资产、零加载失败路径；同时每个机型只是十几行几何，扩机型不用碰渲染器。

机型坐标约定（与 ``_gl_math.rotation_enu`` 配套）：
**X=右翼、Y=机头、Z=上**，原点在机体中心，尺度约 ±1.2 m，
渲染时由 ``map3d_model_scale`` 与场景尺寸做统一缩放。

自动识别只认 ArduPilot 标准参数（``FRAME_CLASS`` / ``FRAME_TYPE`` /
``Q_ENABLE`` / ``Q_FRAME_CLASS`` / ``Q_FRAME_TYPE``，固定翼用 ``TECS_*`` 等特征键）。
识别不出就退 ``arrow``，**不猜**，并把依据原文交给 UI 显示。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

import numpy as np

__all__ = [
    "Mesh", "MeshPart", "ModelSpec", "ModelGuess",
    "MODEL_ORDER", "MODELS", "MODEL_CHOICES", "model_label",
    "build_mesh", "register_model", "detect_model",
    "FRAME_CLASS_CN", "FRAME_TYPE_CN", "COLOR_BODY", "COLOR_ARM",
]

# --------------------------------------------------------------------------- #
# 配色（0..1 RGBA）
# --------------------------------------------------------------------------- #

COLOR_BODY = (0.16, 0.19, 0.22, 1.0)
COLOR_ARM = (0.42, 0.47, 0.52, 1.0)
COLOR_ROTOR = (0.55, 0.72, 0.84, 0.72)
COLOR_NOSE = (1.00, 0.23, 0.19, 1.0)
COLOR_TAIL = (0.85, 0.88, 0.91, 1.0)
COLOR_AXIS_X = (1.00, 0.30, 0.28, 1.0)      # 右
COLOR_AXIS_Y = (0.35, 1.00, 0.45, 1.0)      # 前
COLOR_AXIS_Z = (0.35, 0.65, 1.00, 1.0)      # 上


# --------------------------------------------------------------------------- #
# 网格
# --------------------------------------------------------------------------- #


def _empty_tris() -> np.ndarray:
    return np.empty((0, 3, 3), dtype=np.float64)


def _empty_lines() -> np.ndarray:
    return np.empty((0, 2, 3), dtype=np.float64)


@dataclass
class MeshPart:
    """同色的一块几何：三角形 + 线段。"""

    color: tuple[float, float, float, float]
    tris: np.ndarray = field(default_factory=_empty_tris)
    lines: np.ndarray = field(default_factory=_empty_lines)


@dataclass
class Mesh:
    parts: list[MeshPart] = field(default_factory=list)

    def add(self, part: MeshPart) -> None:
        self.parts.append(part)

    def bounds(self) -> tuple[np.ndarray, np.ndarray]:
        pts: list[np.ndarray] = []
        for p in self.parts:
            if p.tris.size:
                pts.append(p.tris.reshape(-1, 3))
            if p.lines.size:
                pts.append(p.lines.reshape(-1, 3))
        if not pts:
            return np.zeros(3), np.zeros(3)
        a = np.concatenate(pts, axis=0)
        a = a[np.isfinite(a).all(axis=1)]
        if not a.size:
            return np.zeros(3), np.zeros(3)
        return a.min(axis=0), a.max(axis=0)

    def tri_count(self) -> int:
        return sum(int(p.tris.shape[0]) for p in self.parts)

    def line_count(self) -> int:
        return sum(int(p.lines.shape[0]) for p in self.parts)

    def is_empty(self) -> bool:
        return self.tri_count() == 0 and self.line_count() == 0


# --------------------------------------------------------------------------- #
# 几何原语
# --------------------------------------------------------------------------- #


def _quad(p0, p1, p2, p3) -> np.ndarray:
    a, b, c, d = (np.asarray(v, dtype=np.float64) for v in (p0, p1, p2, p3))
    return np.array([[a, b, c], [a, c, d]], dtype=np.float64)


def _box(cx: float, cy: float, cz: float,
         sx: float, sy: float, sz: float) -> np.ndarray:
    """轴对齐长方体 → 12 个三角形。"""
    x0, x1 = cx - sx / 2, cx + sx / 2
    y0, y1 = cy - sy / 2, cy + sy / 2
    z0, z1 = cz - sz / 2, cz + sz / 2
    p = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
         (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    faces = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4),
             (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
    return np.concatenate([_quad(p[a], p[b], p[c], p[d]) for a, b, c, d in faces], axis=0)


def _beam(p0, p1, width: float, height: float) -> np.ndarray:
    """两点之间的矩形梁（机臂）。"""
    a = np.asarray(p0, dtype=np.float64)
    b = np.asarray(p1, dtype=np.float64)
    d = b - a
    n = float(np.linalg.norm(d))
    if n < 1e-9:
        return _empty_tris()
    d = d / n
    ref = np.array([0.0, 0.0, 1.0])
    if abs(float(np.dot(d, ref))) > 0.98:
        ref = np.array([1.0, 0.0, 0.0])
    side = np.cross(d, ref)
    side /= max(1e-9, float(np.linalg.norm(side)))
    up = np.cross(side, d)
    up /= max(1e-9, float(np.linalg.norm(up)))
    hw, hh = width / 2.0, height / 2.0
    corners_a = [a - side * hw - up * hh, a + side * hw - up * hh,
                 a + side * hw + up * hh, a - side * hw + up * hh]
    corners_b = [b - side * hw - up * hh, b + side * hw - up * hh,
                 b + side * hw + up * hh, b - side * hw + up * hh]
    tris = []
    for i in range(4):
        j = (i + 1) % 4
        tris.append(_quad(corners_a[i], corners_a[j], corners_b[j], corners_b[i]))
    tris.append(_quad(*corners_a[::-1]))
    tris.append(_quad(*corners_b))
    return np.concatenate(tris, axis=0)


def _disc(cx: float, cy: float, cz: float, r: float, n: int = 18,
          axis: str = "z") -> np.ndarray:
    """圆盘（螺旋桨/机身盖）。"""
    ang = np.linspace(0.0, 2.0 * math.pi, int(max(6, n)), endpoint=False)
    ring = []
    for a in ang:
        if axis == "z":
            ring.append((cx + r * math.cos(a), cy + r * math.sin(a), cz))
        elif axis == "y":
            ring.append((cx + r * math.cos(a), cy, cz + r * math.sin(a)))
        else:
            ring.append((cx, cy + r * math.cos(a), cz + r * math.sin(a)))
    c = (cx, cy, cz)
    return np.array([[np.asarray(c), np.asarray(ring[i]), np.asarray(ring[(i + 1) % len(ring)])]
                     for i in range(len(ring))], dtype=np.float64)


def _ring(cx: float, cy: float, cz: float, r: float, n: int = 20,
          axis: str = "z") -> np.ndarray:
    ang = np.linspace(0.0, 2.0 * math.pi, int(max(6, n)) + 1)
    pts = []
    for a in ang:
        if axis == "z":
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a), cz))
        elif axis == "y":
            pts.append((cx + r * math.cos(a), cy, cz + r * math.sin(a)))
        else:
            pts.append((cx, cy + r * math.cos(a), cz + r * math.sin(a)))
    return np.array([[np.asarray(pts[i]), np.asarray(pts[i + 1])]
                     for i in range(len(pts) - 1)], dtype=np.float64)


def _cone(base, tip, r: float, n: int = 16) -> np.ndarray:
    b = np.asarray(base, dtype=np.float64)
    t = np.asarray(tip, dtype=np.float64)
    d = t - b
    ln = float(np.linalg.norm(d))
    if ln < 1e-9:
        return _empty_tris()
    d = d / ln
    ref = np.array([0.0, 0.0, 1.0]) if abs(d[2]) < 0.9 else np.array([1.0, 0.0, 0.0])
    u = np.cross(d, ref)
    u /= max(1e-9, float(np.linalg.norm(u)))
    v = np.cross(d, u)
    ang = np.linspace(0.0, 2.0 * math.pi, int(max(6, n)), endpoint=False)
    ring = [b + r * (math.cos(a) * u + math.sin(a) * v) for a in ang]
    tris = [[t, ring[i], ring[(i + 1) % len(ring)]] for i in range(len(ring))]
    tris += [[b, ring[(i + 1) % len(ring)], ring[i]] for i in range(len(ring))]
    return np.array(tris, dtype=np.float64)


# --------------------------------------------------------------------------- #
# 机型注册表
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ModelSpec:
    id: str
    label: str
    kind: str                      # multirotor | plane | vtol | symbol
    motors: int = 0
    note: str = ""


MODEL_ORDER: tuple[str, ...] = (
    "quad_x", "quad_h", "quad_plus", "hexa_x", "octa_x", "plane", "vtol", "arrow",
)

MODELS: dict[str, ModelSpec] = {
    "quad_x": ModelSpec("quad_x", "四轴 X 型", "multirotor", 4, "ArduCopter FRAME_CLASS=1 / FRAME_TYPE=X"),
    "quad_h": ModelSpec("quad_h", "四轴 H 型", "multirotor", 4, "FRAME_TYPE=H（H 形机架）"),
    "quad_plus": ModelSpec("quad_plus", "四轴 + 型", "multirotor", 4, "FRAME_TYPE=Plus"),
    "hexa_x": ModelSpec("hexa_x", "六轴 X 型", "multirotor", 6, "FRAME_CLASS=2（含 Y6 近似）"),
    "octa_x": ModelSpec("octa_x", "八轴 X 型", "multirotor", 8, "FRAME_CLASS=3/4"),
    "plane": ModelSpec("plane", "固定翼", "plane", 1, "ArduPlane"),
    "vtol": ModelSpec("vtol", "垂起固定翼", "vtol", 5, "Q_ENABLE=1"),
    "arrow": ModelSpec("arrow", "箭头 / 坐标系", "symbol", 0, "识别不出机型时的通用指示"),
}

#: UI 下拉用：(值, 中文名)。auto 由调用方自行加在最前。
MODEL_CHOICES: tuple[tuple[str, str], ...] = tuple((m, MODELS[m].label) for m in MODEL_ORDER)

_BUILDERS: dict[str, Callable[[], Mesh]] = {}


def register_model(spec: ModelSpec, builder: Callable[[], Mesh]) -> None:
    """扩展接口：注册自定义机型（网格由外部提供，零文件依赖）。"""
    MODELS[spec.id] = spec
    _BUILDERS[spec.id] = builder


def model_label(model_id: str) -> str:
    return MODELS.get(str(model_id), MODELS["arrow"]).label


# --------------------------------------------------------------------------- #
# 各机型网格
# --------------------------------------------------------------------------- #


def _body() -> list[MeshPart]:
    return [
        MeshPart(COLOR_BODY, tris=np.concatenate(
            [_disc(0.0, 0.0, 0.0, 0.30, 24), _box(0, 0, 0, 0.34, 0.50, 0.16)], axis=0)),
        MeshPart(COLOR_TAIL, tris=_box(0, -0.24, 0.10, 0.20, 0.32, 0.06)),
    ]


def _nose(y: float = 1.02) -> MeshPart:
    return MeshPart(COLOR_NOSE, tris=_cone((0, y - 0.30, 0.02), (0, y + 0.22, 0.02), 0.075, 14))


def _rotor(x: float, y: float, z: float = 0.09) -> MeshPart:
    return MeshPart(COLOR_ROTOR, tris=_disc(x, y, z, 0.23, 18),
                    lines=_ring(x, y, z + 0.002, 0.23, 18))


def _multirotor(angles: Sequence[float], arm_len: float = 1.0) -> Mesh:
    mesh = Mesh()
    for p in _body():
        mesh.add(p)
    arms = []
    for a in angles:
        r = math.radians(float(a))
        x, y = arm_len * math.sin(r), arm_len * math.cos(r)
        arms.append(_beam((0, 0, 0.0), (x, y, 0.0), 0.075, 0.055))
    mesh.add(MeshPart(COLOR_ARM, tris=np.concatenate(arms, axis=0)))
    for a in angles:
        r = math.radians(float(a))
        mesh.add(_rotor(arm_len * math.sin(r), arm_len * math.cos(r)))
    mesh.add(_nose(arm_len + 0.06))
    return mesh


def _quad_h() -> Mesh:
    """H 型：两侧纵梁 + 前后横梁，电机在四角。"""
    mesh = Mesh()
    for p in _body():
        mesh.add(p)
    bars = [
        _beam((0.62, -0.56, 0.0), (0.62, 0.56, 0.0), 0.075, 0.06),
        _beam((-0.62, -0.56, 0.0), (-0.62, 0.56, 0.0), 0.075, 0.06),
        _beam((-0.62, 0.56, 0.0), (0.62, 0.56, 0.0), 0.07, 0.05),
        _beam((-0.62, -0.56, 0.0), (0.62, -0.56, 0.0), 0.07, 0.05),
        _beam((-0.30, 0.0, 0.0), (0.30, 0.0, 0.0), 0.09, 0.05),
    ]
    mesh.add(MeshPart(COLOR_ARM, tris=np.concatenate(bars, axis=0)))
    for x in (-0.62, 0.62):
        for y in (-0.56, 0.56):
            mesh.add(_rotor(x, y))
    mesh.add(_nose(1.02))
    return mesh


def _plane() -> Mesh:
    mesh = Mesh()
    fus = [_beam((0, -0.95, 0.0), (0, 0.95, 0.0), 0.22, 0.24),
           _beam((-1.10, 0.10, 0.04), (1.10, 0.10, 0.04), 0.06, 0.34),
           _beam((-0.45, -0.80, 0.02), (0.45, -0.80, 0.02), 0.05, 0.20),
           _beam((0, -0.92, 0.04), (0, -0.52, 0.40), 0.05, 0.16)]
    mesh.add(MeshPart(COLOR_BODY, tris=np.concatenate(fus, axis=0)))
    mesh.add(MeshPart(COLOR_TAIL, tris=_box(0, 0.86, 0.16, 0.10, 0.18, 0.26)))
    mesh.add(MeshPart(COLOR_NOSE, tris=_cone((0, 0.90, 0.0), (0, 1.22, 0.0), 0.12, 16)))
    mesh.add(MeshPart(COLOR_ROTOR, tris=_disc(0, 1.10, 0.0, 0.34, 2, axis="y"),
                      lines=_ring(0, 1.10, 0.0, 0.34, 20, axis="y")))
    return mesh


def _vtol() -> Mesh:
    mesh = _plane()
    booms = [_beam((-0.70, -0.35, -0.12), (-0.70, 0.35, -0.12), 0.06, 0.06),
             _beam((0.70, -0.35, -0.12), (0.70, 0.35, -0.12), 0.06, 0.06),
             _beam((-1.10, 0.10, -0.12), (-0.70, 0.10, -0.12), 0.05, 0.05),
             _beam((1.10, 0.10, -0.12), (0.70, 0.10, -0.12), 0.05, 0.05)]
    mesh.add(MeshPart(COLOR_ARM, tris=np.concatenate(booms, axis=0)))
    for x in (-0.70, 0.70):
        for y in (-0.35, 0.35):
            mesh.add(_rotor(x, y, -0.10))
    return mesh


def _arrow() -> Mesh:
    """通用箭头：三轴 + 机头锥 + 水平环，纯线条为主，任何日志都能显示。"""
    ls = []
    for a, b in (((0, 0, 0), (1.2, 0, 0)), ((0, 0, 0), (-1.2, 0, 0)),
                 ((0, 0, 0), (0, 1.2, 0)), ((0, 0, 0), (0, -1.2, 0)),
                 ((0, 0, 0), (0, 0, 0.8)), ((0, 0, 0), (0, 0, -0.5))):
        ls.append(np.array([a, b], dtype=np.float64))
    mesh = Mesh()
    mesh.add(MeshPart(COLOR_AXIS_X, lines=np.array([ls[0], ls[1]])))
    mesh.add(MeshPart(COLOR_AXIS_Y, lines=np.array([ls[2], ls[3]])))
    mesh.add(MeshPart(COLOR_AXIS_Z, lines=np.array([ls[4], ls[5]])))
    mesh.add(MeshPart(COLOR_NOSE, tris=_cone((0, 0.75, 0), (0, 1.15, 0), 0.11, 16)))
    mesh.add(MeshPart(COLOR_TAIL, lines=_ring(0, 0, 0, 0.55, 24)))
    return mesh


_BUILDERS.update({
    "quad_x": lambda: _multirotor((45, 135, 225, 315)),
    "quad_h": _quad_h,
    "quad_plus": lambda: _multirotor((0, 90, 180, 270)),
    "hexa_x": lambda: _multirotor((30, 90, 150, 210, 270, 330)),
    "octa_x": lambda: _multirotor(tuple(22.5 + 45.0 * i for i in range(8))),
    "plane": _plane,
    "vtol": _vtol,
    "arrow": _arrow,
})


@lru_cache(maxsize=32)
def build_mesh(model_id: str) -> Mesh:
    """取内置机型网格（带缓存）。未知 id 退 arrow，不抛异常。"""
    fn = _BUILDERS.get(str(model_id))
    if fn is None:
        fn = _BUILDERS["arrow"]
    return fn()


# --------------------------------------------------------------------------- #
# 参数自动识别
# --------------------------------------------------------------------------- #

#: ArduPilot FRAME_CLASS（Copter）
FRAME_CLASS_CN: dict[int, str] = {
    0: "未定义", 1: "四轴", 2: "六轴", 3: "八轴", 4: "八轴四旋翼",
    5: "Y6", 6: "直升机", 7: "三轴", 8: "单轴", 9: "同轴双桨",
    10: "双轴", 11: "双旋翼直升机", 12: "十二轴", 13: "四旋翼直升机",
    14: "十轴", 15: "脚本矩阵", 16: "六自由度脚本", 17: "动态脚本",
    18: "六轴（DodecaHexa）",
}

#: ArduPilot FRAME_TYPE
FRAME_TYPE_CN: dict[int, str] = {
    0: "+ 型", 1: "X 型", 2: "V 型", 3: "H 型", 4: "VTail",
    5: "Y4", 10: "BetaFlight X", 11: "DJI X", 12: "顺时针 X",
    15: "I 型", 16: "X 型", 17: "BF X", 18: "BF X 反向", 19: "BF X 顺时针",
}


@dataclass(frozen=True)
class ModelGuess:
    """自动识别结果。``basis`` 直接给 UI 显示；``evidence`` 是参与判定的参数原值。"""

    model_id: str
    label: str
    auto: bool = True
    basis: str = ""
    evidence: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.model_id, "label": self.label, "auto": self.auto,
                "basis": self.basis, "evidence": dict(self.evidence)}


def _val(params: Mapping[str, Any], name: str) -> Optional[float]:
    """兼容 ``store.params()`` 的 (值, 默认值) 与非元组映射。"""
    if name not in params:
        return None
    v = params.get(name)
    if isinstance(v, (tuple, list)):
        v = v[0] if v else None
    try:
        f = float(v)                       # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _has_prefix(params: Mapping[str, Any], prefixes: Iterable[str]) -> Optional[str]:
    for k in params:
        for p in prefixes:
            if str(k).startswith(p):
                return str(k)
    return None


def _quad_from_type(frame_type: Optional[int]) -> tuple[str, str]:
    """四轴按 FRAME_TYPE 细分。返回 (model_id, 说明)。"""
    if frame_type is None:
        return "quad_x", "FRAME_TYPE 缺失，按 X 型"
    t = int(round(frame_type))
    if t == 0:
        return "quad_plus", f"FRAME_TYPE={t}（{FRAME_TYPE_CN.get(t, '?')}）"
    if t in (3, 18):
        return "quad_h", f"FRAME_TYPE={t}（{FRAME_TYPE_CN.get(t, '?')}）"
    return "quad_x", f"FRAME_TYPE={t}（{FRAME_TYPE_CN.get(t, 'X 类')}）"


def _frame_class_model(fc: int, ft: Optional[int]) -> tuple[Optional[str], str, str]:
    """FRAME_CLASS/FRAME_TYPE → (model_id | None, 依据, 附加说明)。"""
    fc_name = FRAME_CLASS_CN.get(int(fc), f"未知({fc})")
    if int(fc) == 1:
        mid, extra = _quad_from_type(ft)
        return mid, f"FRAME_CLASS=1（{fc_name}）、{extra}", ""
    if int(fc) == 2:
        return "hexa_x", f"FRAME_CLASS=2（{fc_name}）", ""
    if int(fc) in (3, 4):
        return "octa_x", f"FRAME_CLASS={int(fc)}（{fc_name}）", ""
    if int(fc) == 5:
        return "hexa_x", f"FRAME_CLASS=5（{fc_name}）", "Y6 按六轴 X 型近似显示"
    if int(fc) == 14:
        return "octa_x", f"FRAME_CLASS=14（{fc_name}）", "十轴按八轴 X 型近似显示"
    if int(fc) in (0,):
        return None, f"FRAME_CLASS=0（{fc_name}）", ""
    return None, f"FRAME_CLASS={int(fc)}（{fc_name}）", "内置模型无对应机架，改用通用箭头"


def detect_model(params: Optional[Mapping[str, Any]]) -> ModelGuess:
    """按全量参数推断默认 3D 机型。永不抛异常。"""
    p: Mapping[str, Any] = params or {}
    ev: dict[str, float] = {}

    def keep(name: str) -> Optional[float]:
        v = _val(p, name)
        if v is not None:
            ev[name] = v
        return v

    q_enable = keep("Q_ENABLE")
    q_fc = keep("Q_FRAME_CLASS")
    q_ft = keep("Q_FRAME_TYPE")
    fc = keep("FRAME_CLASS")
    ft = keep("FRAME_TYPE")

    # 1) 垂起固定翼优先：Q_ENABLE=1 时 FRAME_CLASS 没有意义
    if q_enable is not None and q_enable > 0.5:
        frame = int(round(q_fc)) if q_fc is not None else 1
        ftype = int(round(q_ft)) if q_ft is not None else 1
        if frame == 1:
            mid, extra = _quad_from_type(ftype)
            note = f"Q_ENABLE=1（垂起）、Q_FRAME_CLASS=1、Q_FRAME_TYPE={ftype}"
            return ModelGuess("vtol", model_label("vtol"), True,
                              f"{note}；多旋翼部分按{model_label(mid)}显示", dict(ev))
        note = f"Q_ENABLE=1（垂起）、Q_FRAME_CLASS={frame}、Q_FRAME_TYPE={ftype}"
        return ModelGuess("vtol", model_label("vtol"), True, note, dict(ev))

    # 2) 多旋翼：Copter 的 FRAME_CLASS
    if fc is not None and int(round(fc)) != 0:
        mid, basis, extra = _frame_class_model(int(round(fc)), ft)
        if mid:
            text = basis + (f"；{extra}" if extra else "")
            return ModelGuess(mid, model_label(mid), True, text, dict(ev))
        return ModelGuess("arrow", model_label("arrow"), True,
                          basis + (f"；{extra}" if extra else ""), dict(ev))

    # 3) 固定翼特征键（ArduPlane 独有的调参组）
    plane_key = _has_prefix(p, ("TECS_", "PTCH2SRV_", "RLL2SRV_", "ARSPD_TYPE",
                                "KFF_", "Q_PITCH2SRV_"))
    if plane_key:
        return ModelGuess("plane", model_label("plane"), True,
                          f"参数含固定翼特征键 {plane_key}（无多旋翼 FRAME_CLASS）", dict(ev))

    # 4) 兜底
    if not p:
        basis = "日志没有参数表，按通用箭头显示"
    else:
        basis = "未找到 FRAME_CLASS / Q_ENABLE / 固定翼特征参数，按通用箭头显示"
    return ModelGuess("arrow", model_label("arrow"), True, basis, dict(ev))
