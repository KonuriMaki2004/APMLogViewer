# -*- coding: utf-8 -*-
"""_gl_math —— 3D 视图的纯数学层（不依赖 Qt，便于 offscreen 单测）。

约定
----
* 坐标系：局部 ENU，**X=东、Y=北、Z=上**，右手系。
* 矩阵一律 **4×4 行主序 numpy**；上传 GL 时用 ``QMatrix4x4(*m.flatten())``
  （QMatrix4x4 的 16 参数构造器也是行主序，内部自行转列主序）。
* 相机俯仰 ``pitch`` 为仰角（度），方位 ``yaw`` 自北顺时针（度）。
* 机体模型坐标：**X=右翼、Y=机头、Z=上**（yaw=0 时机头朝北）。
  姿态旋转顺序 roll → pitch → yaw：
  ``R = Rz_cw(yaw) · Rx(pitch) · Ry(roll)``。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable

import numpy as np

__all__ = [
    "perspective", "look_at", "translation", "scaling", "rotation_xyz",
    "rotation_enu", "model_matrix", "project", "OrbitCamera",
    "FrameMatrices", "lerp_angle_deg", "interp_attitude",
    "world_per_pixel", "model_world_scale", "distance_decimate_indices",
    "douglas_peucker_3d",
]

_EPS = 1e-9


def _f(v: float) -> float:
    return float(v) if math.isfinite(float(v)) else 0.0


def perspective(fovy_deg: float, aspect: float, near: float, far: float) -> np.ndarray:
    """标准 OpenGL 右手系透视投影（深度 -1..1）。"""
    fovy = math.radians(max(1e-3, min(179.0, _f(fovy_deg))))
    a = max(1e-6, _f(aspect))
    n = max(1e-6, _f(near))
    f = max(n + 1e-6, _f(far))
    t = 1.0 / math.tan(fovy / 2.0)
    m = np.zeros((4, 4), dtype=np.float64)
    m[0, 0] = t / a
    m[1, 1] = t
    m[2, 2] = (f + n) / (n - f)
    m[2, 3] = 2.0 * f * n / (n - f)
    m[3, 2] = -1.0
    return m


def look_at(eye, target, up=(0.0, 0.0, 1.0)) -> np.ndarray:
    """视图矩阵（世界 → 相机）。eye/target/up 为 3 维向量。"""
    e = np.asarray(eye, dtype=np.float64).reshape(3)
    t = np.asarray(target, dtype=np.float64).reshape(3)
    u = np.asarray(up, dtype=np.float64).reshape(3)
    f = t - e
    nf = float(np.linalg.norm(f))
    if nf < _EPS:
        f = np.array([0.0, 0.0, -1.0])
    else:
        f = f / nf
    # up 与视线几乎平行时换一个参考轴，避免叉积退化（俯视视角）
    if abs(float(np.dot(f, u))) > 0.9995:
        u = np.array([0.0, 1.0, 0.0]) if abs(f[1]) < 0.9 else np.array([1.0, 0.0, 0.0])
    s = np.cross(f, u)
    ns = float(np.linalg.norm(s))
    if ns < _EPS:
        s = np.array([1.0, 0.0, 0.0])
    else:
        s = s / ns
    v = np.cross(s, f)
    m = np.eye(4, dtype=np.float64)
    m[0, :3] = s
    m[1, :3] = v
    m[2, :3] = -f
    m[0, 3] = -float(np.dot(s, e))
    m[1, 3] = -float(np.dot(v, e))
    m[2, 3] = float(np.dot(f, e))
    return m


def translation(x: float, y: float, z: float) -> np.ndarray:
    m = np.eye(4, dtype=np.float64)
    m[0, 3], m[1, 3], m[2, 3] = _f(x), _f(y), _f(z)
    return m


def scaling(s: float) -> np.ndarray:
    k = _f(s)
    m = np.eye(4, dtype=np.float64)
    m[0, 0] = m[1, 1] = m[2, 2] = k
    return m


def _rx(a: float) -> np.ndarray:
    c, s = math.cos(a), math.sin(a)
    return np.array([[1, 0, 0], [0, c, -s], [0, s, c]], dtype=np.float64)


def _ry(a: float) -> np.ndarray:
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]], dtype=np.float64)


def _rz_cw(a: float) -> np.ndarray:
    """绕 +Z 顺时针（自上方看），把 +Y(北) 转向 +X(东)。"""
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, s, 0], [-s, c, 0], [0, 0, 1]], dtype=np.float64)


def rotation_enu(roll_deg: float, pitch_deg: float, yaw_deg: float) -> np.ndarray:
    """ArduPilot 姿态（度）→ ENU 下的 3×3 机体旋转。

    * yaw：0=北、顺时针为正 → 机头 (+Y) 转向东。
    * pitch：抬头为正 → 机头抬向 +Z。
    * roll：右翼下沉为正 → 右翼 (+X) 压向 -Z。
    """
    r = math.radians(_f(roll_deg))
    p = math.radians(_f(pitch_deg))
    y = math.radians(_f(yaw_deg))
    return _rz_cw(y) @ _rx(p) @ _ry(r)


def rotation_xyz(roll_deg: float, pitch_deg: float, yaw_deg: float) -> np.ndarray:
    """rotation_enu 的 4×4 版本（便于与世界变换相乘）。"""
    m = np.eye(4, dtype=np.float64)
    m[:3, :3] = rotation_enu(roll_deg, pitch_deg, yaw_deg)
    return m


def model_matrix(pos, roll_deg: float, pitch_deg: float, yaw_deg: float,
                 scale: float = 1.0) -> np.ndarray:
    """机体世界变换：平移 · 旋转 · 缩放。"""
    p = np.asarray(pos, dtype=np.float64).reshape(3)
    return translation(*p) @ rotation_xyz(roll_deg, pitch_deg, yaw_deg) @ scaling(scale)


def project(mvp: np.ndarray, pts, width: int, height: int
            ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """把 ENU 点投影到屏幕。

    返回 ``(screen_xy, depth, w)``；``screen_xy`` 为 (N,2)，原点在左上；
    ``depth`` 是 NDC z（-1..1），``w`` 是裁剪空间 w（<=0 表示在相机后方）。
    """
    a = np.asarray(pts, dtype=np.float64)
    single = a.ndim == 1
    if single:
        a = a.reshape(1, 3)
    n = a.shape[0]
    homo = np.concatenate([a, np.ones((n, 1), dtype=np.float64)], axis=1)
    clip = homo @ np.asarray(mvp, dtype=np.float64).T
    w = clip[:, 3].copy()
    safe = np.where(np.abs(w) < 1e-9, 1e-9, w)
    ndc = clip[:, :3] / safe[:, None]
    sx = (ndc[:, 0] + 1.0) * 0.5 * float(max(1, width))
    sy = (1.0 - ndc[:, 1]) * 0.5 * float(max(1, height))
    out = np.stack([sx, sy], axis=1)
    if single:
        return out[0], np.array([ndc[0, 2]]), np.array([w[0]])
    return out, ndc[:, 2], w


def _norm(v) -> np.ndarray:
    a = np.asarray(v, dtype=np.float64).reshape(3)
    n = float(np.linalg.norm(a))
    return a / n if n > _EPS else np.array([0.0, 0.0, 1.0])


def camera_view_heading(yaw_deg: float, pitch_deg: float) -> float:
    """相机实际注视方位角（度，[0, 360)，0=正北、90=正东、180=正南、270=正西）。

    ``OrbitCamera.yaw`` 表示相机眼睛相对目标的方位（0°=相机在正北朝南看），
    因此水平注视方向为 ``(yaw + 180°) % 360°``；当 ``|pitch| > 89°`` 进入
    俯视锁北模式时，``up()`` 固定指向正北 ``+Y``，屏幕上方即为正北（0°）。
    """
    if abs(_f(pitch_deg)) > 89.0:
        return 0.0
    return (_f(yaw_deg) + 180.0) % 360.0


@dataclass
class OrbitCamera:
    """球坐标轨道相机。target 为 ENU 注视点，distance 为米，角度为度。"""

    target: np.ndarray = field(default_factory=lambda: np.zeros(3, dtype=np.float64))
    distance: float = 100.0
    yaw: float = -145.0
    pitch: float = 30.0
    fov: float = 45.0
    min_distance: float = 0.5
    max_distance: float = 2.0e6

    MIN_PITCH: float = -89.0
    MAX_PITCH: float = 89.5

    # ---------------------------------------------------------------- 基本量
    def eye(self) -> np.ndarray:
        az = math.radians(_f(self.yaw))
        el = math.radians(max(self.MIN_PITCH, min(self.MAX_PITCH, _f(self.pitch))))
        d = max(self.min_distance, min(self.max_distance, _f(self.distance)))
        return np.asarray(self.target, dtype=np.float64) + d * np.array(
            [math.cos(el) * math.sin(az), math.cos(el) * math.cos(az), math.sin(el)])

    def up(self) -> np.ndarray:
        """俯视时改用 +Y（北）作 up，避免 lookAt 退化且保证“北朝上”。"""
        return np.array([0.0, 1.0, 0.0]) if abs(_f(self.pitch)) > 89.0 else np.array([0.0, 0.0, 1.0])

    def view_heading(self) -> float:
        """返回相机当前注视方位角（度，[0, 360)，0=正北、顺时针）。"""
        return camera_view_heading(self.yaw, self.pitch)

    def view(self) -> np.ndarray:
        return look_at(self.eye(), self.target, self.up())

    def projection(self, aspect: float, near: float | None = None,
                   far: float | None = None) -> np.ndarray:
        d = max(1e-3, _f(self.distance))
        n = max(1e-3, d * 1e-3) if near is None else near
        f = max(n * 10.0, d * 50.0 + n) if far is None else far
        return perspective(self.fov, aspect, n, f)

    def mvp(self, width: int, height: int) -> np.ndarray:
        asp = float(max(1, width)) / float(max(1, height))
        return self.projection(asp) @ self.view()

    # ---------------------------------------------------------------- 操作
    def orbit(self, dyaw: float, dpitch: float) -> None:
        self.yaw = (float(self.yaw) + float(dyaw) + 180.0) % 360.0 - 180.0
        self.pitch = max(self.MIN_PITCH, min(self.MAX_PITCH, float(self.pitch) + float(dpitch)))

    def zoom(self, steps: float) -> None:
        k = 0.9 ** float(steps)
        self.distance = max(self.min_distance,
                            min(self.max_distance, max(1e-3, _f(self.distance)) * k))

    def pan_pixels(self, dx: float, dy: float, width: int, height: int) -> None:
        """按屏幕像素平移注视点（右手拖动画面跟手）。"""
        h = float(max(1, height))
        wpp = 2.0 * max(1e-3, _f(self.distance)) * math.tan(math.radians(self.fov) / 2.0) / h
        # 相机右方向 = normalize(cross(forward, up))
        fwd = _norm(np.asarray(self.target, dtype=np.float64) - self.eye())
        right = np.cross(fwd, self.up())
        if float(np.linalg.norm(right)) < _EPS:
            right = np.array([1.0, 0.0, 0.0])
        right = _norm(right)
        up = _norm(np.cross(right, fwd))
        self.target = np.asarray(self.target, dtype=np.float64) + (-dx * wpp) * right + (dy * wpp) * up

    def frame(self, lo, hi, pad: float = 1.25) -> None:
        """把包围盒收进视野：center 为注视点，distance 按对角线估。"""
        a = np.asarray(lo, dtype=np.float64).reshape(3)
        b = np.asarray(hi, dtype=np.float64).reshape(3)
        if not (np.isfinite(a).all() and np.isfinite(b).all()):
            return
        self.target = (a + b) * 0.5
        ext = float(np.linalg.norm(b - a))
        if not math.isfinite(ext) or ext < 1e-3:
            ext = 10.0
        self.distance = max(self.min_distance, ext * 1.35 * max(1.0, float(pad)))

    def preset(self, name: str) -> None:
        """快捷视角：top / east / north / iso。"""
        n = str(name or "").lower()
        if n in ("top", "俯视", "顶视"):
            # 相机放在正南侧（yaw=180°）：俯视锁北与微微抬起视角衔接平滑，不会 180° 翻转
            self.yaw, self.pitch = 180.0, 89.4
        elif n in ("east", "东向", "东视"):
            self.yaw, self.pitch = 90.0, 0.0
        elif n in ("north", "北向", "北视"):
            self.yaw, self.pitch = 0.0, 0.0
        else:
            # 相机在西南侧朝东北 35° 看：与 2D 地图“上北右东”方位一致
            self.yaw, self.pitch = -145.0, 32.0


@dataclass
class FrameMatrices:
    """每帧统一维护 P / V / PV，所有渲染 pass 仅提供各自 M（默认单位阵）。"""

    P: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float64))
    V: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float64))
    PV: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float64))

    def update(self, cam: OrbitCamera, width: int, height: int,
               scene_radius: float = 0.0) -> "FrameMatrices":
        asp = float(max(1, width)) / float(max(1, height))
        d = max(1e-3, _f(cam.distance))
        near = max(0.05, d * 1e-3)
        far = max(near * 20.0, d * 50.0 + max(0.0, _f(scene_radius)) * 4.0 + near)
        self.P = cam.projection(asp, near=near, far=far)
        self.V = cam.view()
        self.PV = self.P @ self.V
        return self

    def mvp(self, M: np.ndarray | None = None) -> np.ndarray:
        if M is None:
            return self.PV
        return self.PV @ np.asarray(M, dtype=np.float64)


def lerp_angle_deg(a0: float, a1: float, frac: float) -> float:
    """最短角线性插值（度），正确跨越 359° -> 1° 边界，结果归一化到 [0, 360)。"""
    x0 = _f(a0)
    x1 = _f(a1)
    f = max(0.0, min(1.0, _f(frac)))
    diff = (x1 - x0 + 180.0) % 360.0 - 180.0
    return (x0 + diff * f) % 360.0


def interp_attitude(t: float, att_t: np.ndarray, roll: np.ndarray,
                    pitch: np.ndarray, yaw: np.ndarray,
                    max_gap_s: float = 2.0) -> tuple[float, float, float]:
    """按时间平滑插值 (roll, pitch, yaw)；yaw 走最短角插值，越界或超间隔返回 NaN。"""
    nan3 = (float("nan"), float("nan"), float("nan"))
    if att_t.size == 0 or not math.isfinite(float(t)):
        return nan3
    tt = float(t)
    i = int(np.searchsorted(att_t, tt))
    if i <= 0:
        if abs(float(att_t[0]) - tt) > max_gap_s:
            return nan3
        return (float(roll[0]), float(pitch[0]), float(yaw[0]))
    if i >= att_t.size:
        if abs(float(att_t[-1]) - tt) > max_gap_s:
            return nan3
        return (float(roll[-1]), float(pitch[-1]), float(yaw[-1]))
    j = i - 1
    t0, t1 = float(att_t[j]), float(att_t[i])
    if min(abs(tt - t0), abs(t1 - tt)) > max_gap_s:
        return nan3
    dt = t1 - t0
    f = 0.0 if abs(dt) < 1e-9 else max(0.0, min(1.0, (tt - t0) / dt))
    r0, r1 = float(roll[j]), float(roll[i])
    p0, p1 = float(pitch[j]), float(pitch[i])
    y0, y1 = float(yaw[j]), float(yaw[i])
    r = (r0 + (r1 - r0) * f) if (math.isfinite(r0) and math.isfinite(r1)) else (r0 if math.isfinite(r0) else r1)
    p = (p0 + (p1 - p0) * f) if (math.isfinite(p0) and math.isfinite(p1)) else (p0 if math.isfinite(p0) else p1)
    y = lerp_angle_deg(y0, y1, f) if (math.isfinite(y0) and math.isfinite(y1)) else (y0 if math.isfinite(y0) else y1)
    return (r, p, y)


def world_per_pixel(distance: float, fov_deg: float, height_px: int,
                    dpr: float = 1.0) -> float:
    """给定深度与视口逻辑高，返回中心处每逻辑像素对应的世界米数（m/px）。"""
    d = max(1e-3, _f(distance))
    h = max(1.0, float(height_px))
    fovy = math.radians(max(1.0, min(175.0, _f(fov_deg))))
    _ = dpr  # 保留参数兼容 HiDPI 调用方；height_px 已按逻辑像素计
    return 2.0 * d * math.tan(fovy * 0.5) / h


def model_world_scale(mode: str, scale_factor: float, distance: float,
                      fov_deg: float, height_px: int,
                      pixel_radius: float = 28.0) -> float:
    """计算 3D 机体模型的世界缩放（米）。

    * ``real``：真实尺寸（基准 ~1.0 m × scale_factor，下限 0.25 m）
    * ``boost``：放大倍率模式（按相机距离自适应并乘以 scale_factor，兼容既有视觉）
    * ``fixed_px``：固定屏幕像素大小（``pixel_radius * world_per_pixel * scale_factor``）
    """
    m = str(mode or "fixed_px").strip().lower()
    k = max(0.2, min(10.0, _f(scale_factor) or 1.0))
    if m == "real":
        return max(0.25, min(20.0, 1.0 * k))
    if m == "fixed_px":
        wpp = world_per_pixel(distance, fov_deg, height_px)
        return max(0.25, min(250.0, float(pixel_radius) * wpp * k))
    # boost（兼容旧行为）
    base = max(0.8, min(80.0, max(1e-3, _f(distance)) * 0.024))
    return base * k


def distance_decimate_indices(e: np.ndarray, n: np.ndarray, u: np.ndarray,
                              spacing_m: float = 8.0,
                              max_count: int = 320) -> np.ndarray:
    """按累积三维距离抽稀垂线索引，避免悬停时垂线糊成一片、高速时稀疏断裂。"""
    sz = int(min(e.size, n.size, u.size))
    if sz <= 0:
        return np.empty(0, dtype=np.int64)
    if sz <= 2:
        return np.arange(sz, dtype=np.int64)
    de = np.diff(e[:sz])
    dn = np.diff(n[:sz])
    du = np.diff(u[:sz])
    step_d = np.sqrt(de * de + dn * dn + du * du)
    step_d = np.where(np.isfinite(step_d), step_d, 0.0)
    cum = np.concatenate(([0.0], np.cumsum(step_d)))
    total = float(cum[-1])
    sp = max(0.5, _f(spacing_m))
    if max_count > 2 and total / sp > float(max_count):
        sp = total / float(max_count)
    keep = [0]
    last_d = 0.0
    for i in range(1, sz - 1):
        if float(cum[i]) - last_d >= sp:
            keep.append(i)
            last_d = float(cum[i])
    if keep[-1] != sz - 1:
        keep.append(sz - 1)
    return np.asarray(keep, dtype=np.int64)


def douglas_peucker_3d(pts: np.ndarray, tol_m: float = 0.3,
                       keep_indices: Iterable[int] | None = None) -> np.ndarray:
    """3D Douglas-Peucker 轨迹简化，返回保留的原始下标（升序）。

    ``keep_indices`` 中的强制保留点（如模式切换、事件点）先切段再分别简化。
    """
    p = np.asarray(pts, dtype=np.float64)
    n = int(p.shape[0]) if p.ndim == 2 else 0
    if n <= 2 or tol_m <= 0.0:
        return np.arange(n, dtype=np.int64)
    tol2 = float(tol_m) * float(tol_m)
    anchors = {0, n - 1}
    if keep_indices is not None:
        for idx in keep_indices:
            ii = int(idx)
            if 0 <= ii < n:
                anchors.add(ii)
    ordered = sorted(anchors)
    kept: set[int] = set(ordered)

    def _simplify_range(a: int, b: int) -> None:
        stack = [(a, b)]
        while stack:
            lo, hi = stack.pop()
            if hi - lo <= 1:
                continue
            pa, pb = p[lo], p[hi]
            ab = pb - pa
            ab2 = float(np.dot(ab, ab))
            seg = p[lo + 1:hi] - pa
            if ab2 < 1e-12:
                d2 = np.sum(seg * seg, axis=1)
            else:
                proj = np.clip((seg @ ab) / ab2, 0.0, 1.0)
                diff = seg - proj[:, None] * ab[None, :]
                d2 = np.sum(diff * diff, axis=1)
            rel = int(np.argmax(d2))
            if float(d2[rel]) > tol2:
                mid = lo + 1 + rel
                kept.add(mid)
                stack.append((lo, mid))
                stack.append((mid, hi))

    for s0, s1 in zip(ordered, ordered[1:]):
        _simplify_range(s0, s1)
    return np.asarray(sorted(kept), dtype=np.int64)
