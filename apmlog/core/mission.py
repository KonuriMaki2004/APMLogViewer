# -*- coding: utf-8 -*-
"""apmlog.core.mission —— 由日志航点（CMD）与飞控航点参数推算设定航线。

功能：
1. 从 DataFlash 日志的 ``CMD`` 报文提取完整任务表（兼容 ArduCopter 4.6 ``CMD.CId``、
   4.7 ``CMD.CId`` 与旧版 ``CMD.Cmd``），支持 ``NAV_WAYPOINT (16)``、
   ``NAV_SPLINE_WAYPOINT (82)``、``NAV_TAKEOFF (22)``、``NAV_LAND (21)``、
   ``NAV_RETURN_TO_LAUNCH (20)``、``NAV_LOITER_* (17/18/19)``、
   ``DO_JUMP (177)``、``DO_CHANGE_SPEED (178)``。
2. 读取飞控航点相关参数（自动兼容 ArduCopter 4.7 ``WP_*`` 与 4.6 ``WPNAV_*``）：
   - 巡航速度 ``WP_SPD`` / ``WPNAV_SPEED``
   - 航点半径 ``WP_RADIUS_M`` / ``WPNAV_RADIUS``（及单航点 ``Prm2`` 覆盖）
   - 水平加速度 ``WP_ACC`` / ``WPNAV_ACCEL``
   - 转弯加速度 ``WP_ACC_CNR`` / ``WPNAV_ACCEL_C``（0 时按 ArduPilot 约定取 ``2 * WP_ACC``）
   - 加加速度 ``WP_JERK`` / ``WPNAV_JERK``，爬升/下降速度 ``WP_SPD_UP/DN``
3. 按 ``AC_WPNav`` 拐弯圆角 / 样条几何与梯形加减速运动学推算连续参考轨迹，输出标准
   :class:`~apmlog.core.model.TrackResult`（``key="MISSION"``），可直接参与地图展示与
   :mod:`apmlog.core.trackdiff` 实机偏航对比。
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Optional, Sequence

import numpy as np

from .model import TrackResult

log = logging.getLogger(__name__)

MISSION_KEY = "MISSION"
MISSION_LABEL = "设定航线 (CMD)"

_EARTH_KX = 111320.0
_EARTH_KY = 110574.0

# MAVLink 任务指令 ID
_CMD_NAV_WAYPOINT = 16
_CMD_NAV_LOITER_UNLIM = 17
_CMD_NAV_LOITER_TURNS = 18
_CMD_NAV_LOITER_TIME = 19
_CMD_NAV_RTL = 20
_CMD_NAV_LAND = 21
_CMD_NAV_TAKEOFF = 22
_CMD_NAV_SPLINE_WP = 82
_CMD_DO_JUMP = 177
_CMD_DO_CHANGE_SPEED = 178

_MAX_UNROLLED_STEPS = 800
_MAX_INFINITE_JUMPS = 1


@dataclass(frozen=True)
class MissionParams:
    """从日志参数表中提取的航点导航参数（统一换算为 SI 单位：m、m/s、m/s²）。"""

    speed_mps: float = 10.0
    wp_radius_m: float = 2.0
    accel_mps2: float = 2.5
    accel_c_mps2: float = 5.0
    jerk_mps3: float = 1.0
    speed_up_mps: float = 2.5
    speed_dn_mps: float = 1.5
    rtl_alt_m: float = 15.0
    speed_param_name: str = "默认"
    radius_param_name: str = "默认"

    def as_dict(self) -> dict[str, Any]:
        return {
            "speed_mps": round(self.speed_mps, 3),
            "wp_radius_m": round(self.wp_radius_m, 3),
            "accel_mps2": round(self.accel_mps2, 3),
            "accel_c_mps2": round(self.accel_c_mps2, 3),
            "jerk_mps3": round(self.jerk_mps3, 3),
            "speed_up_mps": round(self.speed_up_mps, 3),
            "speed_dn_mps": round(self.speed_dn_mps, 3),
            "rtl_alt_m": round(self.rtl_alt_m, 3),
            "speed_param": self.speed_param_name,
            "radius_param": self.radius_param_name,
        }


@dataclass(frozen=True)
class CmdItem:
    """单条任务表项（对应一条 CMD 报文）。"""

    cnum: int
    cid: int
    frame: int
    p1: float
    p2: float
    p3: float
    p4: float
    lat: float
    lon: float
    alt: float


@dataclass
class _Node:
    """展开后的单个空间路径节点（局部 ENU + 导航控制属性）。"""

    e: float
    n: float
    u: float
    cid: int
    cnum: int
    speed_mps: float
    radius_m: float
    delay_s: float
    is_spline: bool = False


def _project_enu(lat: float, lon: float, lat0: float, lon0: float) -> tuple[float, float]:
    kx = _EARTH_KX * math.cos(math.radians(lat0))
    return (lon - lon0) * kx, (lat - lat0) * _EARTH_KY


def _enu_to_latlon_np(e: np.ndarray, n: np.ndarray,
                      lat0: float, lon0: float) -> tuple[np.ndarray, np.ndarray]:
    kx = _EARTH_KX * math.cos(math.radians(lat0))
    return lat0 + n / _EARTH_KY, lon0 + e / kx


def _valid_latlon(lat: float, lon: float) -> bool:
    return (
        math.isfinite(lat)
        and math.isfinite(lon)
        and abs(lat) <= 90.0
        and abs(lon) <= 180.0
        and not (abs(lat) < 1e-6 and abs(lon) < 1e-6)
    )


def _read_param(params: dict[str, Any], name: str) -> Optional[float]:
    val = params.get(name)
    if isinstance(val, (tuple, list)):
        val = val[0] if val else None
    elif isinstance(val, dict):
        val = val.get("value")
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return float(val)
    return None


def extract_mission_params(params: dict[str, Any]) -> MissionParams:
    """提取航点导航参数，兼容 ArduCopter 4.7（WP_*，米制）与 ≤4.6（WPNAV_*，厘米制）。"""
    # 巡航速度
    spd = _read_param(params, "WP_SPD")
    spd_src = "WP_SPD"
    if spd is None or spd <= 0.1:
        v_cm = _read_param(params, "WPNAV_SPEED")
        if v_cm is not None and v_cm > 10.0:
            spd = v_cm / 100.0
            spd_src = "WPNAV_SPEED"
        else:
            spd = 10.0
            spd_src = "默认"

    # 航点接收半径
    rad = _read_param(params, "WP_RADIUS_M")
    rad_src = "WP_RADIUS_M"
    if rad is None or rad <= 0.0:
        r_cm = _read_param(params, "WPNAV_RADIUS")
        if r_cm is not None and r_cm > 0.0:
            rad = r_cm / 100.0
            rad_src = "WPNAV_RADIUS"
        else:
            rad = 2.0
            rad_src = "默认"

    # 水平加速度
    acc = _read_param(params, "WP_ACC")
    if acc is None or acc <= 0.05:
        a_cm = _read_param(params, "WPNAV_ACCEL")
        acc = (a_cm / 100.0) if (a_cm is not None and a_cm > 5.0) else 2.5

    # 转弯加速度（ArduPilot 规定 0 = 2 * WP_ACC）
    acc_c = _read_param(params, "WP_ACC_CNR")
    if acc_c is None:
        ac_cm = _read_param(params, "WPNAV_ACCEL_C")
        acc_c = (ac_cm / 100.0) if ac_cm is not None else 0.0
    if acc_c <= 0.05:
        acc_c = 2.0 * acc

    jerk = _read_param(params, "WP_JERK")
    if jerk is None or jerk <= 0.0:
        jerk = _read_param(params, "WPNAV_JERK") or 1.0

    spd_up = _read_param(params, "WP_SPD_UP")
    if spd_up is None or spd_up <= 0.05:
        u_cm = _read_param(params, "WPNAV_SPEED_UP")
        spd_up = (u_cm / 100.0) if (u_cm is not None and u_cm > 5.0) else 2.5

    spd_dn = _read_param(params, "WP_SPD_DN")
    if spd_dn is None or spd_dn <= 0.05:
        d_cm = _read_param(params, "WPNAV_SPEED_DN")
        spd_dn = (d_cm / 100.0) if (d_cm is not None and d_cm > 5.0) else 1.5

    rtl_alt = _read_param(params, "RTL_ALT_M")
    if rtl_alt is None or rtl_alt <= 0.0:
        ra_cm = _read_param(params, "RTL_ALT")
        rtl_alt = (ra_cm / 100.0) if (ra_cm is not None and ra_cm > 0.0) else 15.0

    return MissionParams(
        speed_mps=float(max(0.5, min(60.0, spd))),
        wp_radius_m=float(max(0.1, min(100.0, rad))),
        accel_mps2=float(max(0.1, min(20.0, acc))),
        accel_c_mps2=float(max(0.1, min(40.0, acc_c))),
        jerk_mps3=float(max(0.1, min(50.0, jerk))),
        speed_up_mps=float(max(0.2, min(20.0, spd_up))),
        speed_dn_mps=float(max(0.2, min(20.0, spd_dn))),
        rtl_alt_m=float(max(1.0, min(500.0, rtl_alt))),
        speed_param_name=spd_src,
        radius_param_name=rad_src,
    )


def extract_cmd_items(store: Any) -> list[CmdItem]:
    """从 LogStore 读取最新一份完整 CMD 任务表，按 CNum 升序返回。"""
    if store is None:
        return []
    types = set(store.types()) if hasattr(store, "types") else set()
    if "CMD" not in types:
        return []

    def _col(field: str) -> Optional[np.ndarray]:
        try:
            s = store.series(f"CMD.{field}", max_points=None)
            return np.asarray(s.v, dtype=np.float64)
        except Exception:
            return None

    cid_arr = _col("CId")
    if cid_arr is None:
        cid_arr = _col("Cmd")
    lat_arr = _col("Lat")
    lng_arr = _col("Lng")
    if cid_arr is None or lat_arr is None or lng_arr is None:
        return []
    n = min(cid_arr.size, lat_arr.size, lng_arr.size)
    if n == 0:
        return []

    cnum_arr = _col("CNum")
    frame_arr = _col("Frame")
    alt_arr = _col("Alt")
    p1_arr = _col("Prm1")
    p2_arr = _col("Prm2")
    p3_arr = _col("Prm3")
    p4_arr = _col("Prm4")

    def _at(arr: Optional[np.ndarray], i: int, default: float = 0.0) -> float:
        if arr is None or i >= arr.size:
            return default
        v = float(arr[i])
        return v if math.isfinite(v) else default

    # 若日志内重新上传过任务（CNum 归零重来），拆成多组并取最后一组有效表
    groups: list[dict[int, CmdItem]] = []
    cur: dict[int, CmdItem] = {}
    prev_cnum = -1
    for i in range(n):
        cnum = int(round(_at(cnum_arr, i, float(i))))
        if cnum == 0 and prev_cnum > 0 and cur:
            groups.append(cur)
            cur = {}
        item = CmdItem(
            cnum=cnum,
            cid=int(round(_at(cid_arr, i, 0.0))),
            frame=int(round(_at(frame_arr, i, 3.0))),
            p1=_at(p1_arr, i, 0.0),
            p2=_at(p2_arr, i, 0.0),
            p3=_at(p3_arr, i, 0.0),
            p4=_at(p4_arr, i, 0.0),
            lat=_at(lat_arr, i, math.nan),
            lon=_at(lng_arr, i, math.nan),
            alt=_at(alt_arr, i, math.nan),
        )
        cur[cnum] = item
        prev_cnum = cnum
    if cur:
        groups.append(cur)

    # 选最后一组包含至少 2 个有效空间航点的表（或最后一组）
    chosen = groups[-1]
    for grp in reversed(groups):
        n_wp = sum(
            1 for it in grp.values()
            if it.cnum > 0 and it.cid in (_CMD_NAV_WAYPOINT, _CMD_NAV_SPLINE_WP, _CMD_NAV_TAKEOFF, _CMD_NAV_LAND)
            and _valid_latlon(it.lat, it.lon)
        )
        if n_wp >= 2:
            chosen = grp
            break
    return [chosen[k] for k in sorted(chosen)]


def _infer_infinite_jump_count(store: Any) -> int:
    """当 DO_JUMP 的 Prm2 == -1（无限循环）时，从 MSG 事件里统计实际跳回次数。"""
    try:
        evs = store.events(kinds=("MSG",)) or []
    except Exception:
        return _MAX_INFINITE_JUMPS
    cnt = 0
    for e in evs:
        txt = str(getattr(e, "text", "") or "")
        if "Jump" in txt and "Mission" in txt:
            cnt += 1
    return max(_MAX_INFINITE_JUMPS, min(100, cnt))


def _resolve_alt_rel(item: CmdItem, home_alt_amsl: float, prev_alt: float) -> float:
    if not math.isfinite(item.alt):
        return prev_alt
    # MAV_FRAME_GLOBAL (0) / GLOBAL_INT (5) 为海拔 AMSL，需减 Home 海拔转相对高
    if item.frame in (0, 5) and math.isfinite(home_alt_amsl):
        return float(item.alt - home_alt_amsl)
    # MAV_FRAME_GLOBAL_RELATIVE_ALT (3) / TERRAIN (10) 已是相对 Home 高
    if abs(item.alt) < 1e-6 and math.isfinite(prev_alt) and item.cid != _CMD_NAV_LAND:
        return prev_alt
    return float(item.alt)


def _unroll_mission(
    items: Sequence[CmdItem],
    mp: MissionParams,
    origin_lat: float,
    origin_lon: float,
    home_alt_amsl: float,
    home_enu: tuple[float, float],
    approach_start_enu: Optional[tuple[float, float, float]],
    infinite_jumps: int = _MAX_INFINITE_JUMPS,
) -> tuple[list[_Node], list[dict[str, Any]], int]:
    """按任务顺序与 DO_JUMP/DO_CHANGE_SPEED 展开航点节点序列。

    返回 ``(unrolled_nodes, raw_waypoints_for_display, jump_laps)``。
    """
    by_num = {it.cnum: it for it in items}
    ordered_nums = [it.cnum for it in items if it.cnum > 0]
    if not ordered_nums:
        return [], [], 1

    # 原始航点列表（供 2D/3D 编号标记）
    raw_wps: list[dict[str, Any]] = []
    cur_alt_preview = 0.0
    for it in items:
        if it.cnum <= 0:
            continue
        if it.cid in (_CMD_NAV_WAYPOINT, _CMD_NAV_SPLINE_WP, _CMD_NAV_TAKEOFF, _CMD_NAV_LAND,
                      _CMD_NAV_LOITER_UNLIM, _CMD_NAV_LOITER_TURNS, _CMD_NAV_LOITER_TIME):
            if _valid_latlon(it.lat, it.lon):
                alt_r = _resolve_alt_rel(it, home_alt_amsl, cur_alt_preview)
                cur_alt_preview = alt_r
                raw_wps.append({
                    "seq": len(raw_wps) + 1,
                    "cnum": it.cnum,
                    "cid": it.cid,
                    "lat": float(it.lat),
                    "lon": float(it.lon),
                    "alt": float(alt_r) if math.isfinite(alt_r) else None,
                    "radius_m": float(it.p2) if (it.cid == _CMD_NAV_WAYPOINT and it.p2 > 0.1) else mp.wp_radius_m,
                    "delay_s": float(it.p1) if (it.cid in (_CMD_NAV_WAYPOINT, _CMD_NAV_SPLINE_WP) and it.p1 > 0.0) else 0.0,
                })

    if len(raw_wps) < 1:
        return [], [], 1

    jump_rem: dict[int, int] = {}
    jump_executed = 0
    for it in items:
        if it.cid == _CMD_DO_JUMP and it.cnum > 0:
            rep = int(round(it.p2))
            if rep < 0:
                jump_rem[it.cnum] = max(1, int(infinite_jumps))
            else:
                jump_rem[it.cnum] = max(0, min(200, rep))

    nodes: list[_Node] = []
    cur_spd = mp.speed_mps
    cur_alt = 0.0
    if approach_start_enu is not None:
        cur_alt = approach_start_enu[2]

    idx_map = {cnum: i for i, cnum in enumerate(ordered_nums)}
    pos = 0
    steps = 0
    while 0 <= pos < len(ordered_nums) and steps < _MAX_UNROLLED_STEPS:
        steps += 1
        it = by_num[ordered_nums[pos]]
        if it.cid == _CMD_DO_CHANGE_SPEED:
            if int(round(it.p1)) in (0, 1) and 0.2 < it.p2 <= 60.0:
                cur_spd = float(it.p2)
            pos += 1
            continue
        if it.cid == _CMD_DO_JUMP:
            target = int(round(it.p1))
            rem = jump_rem.get(it.cnum, 0)
            if rem > 0 and target in idx_map:
                jump_rem[it.cnum] = rem - 1
                jump_executed += 1
                pos = idx_map[target]
                continue
            pos += 1
            continue

        if it.cid == _CMD_NAV_RTL:
            alt_r = max(cur_alt, mp.rtl_alt_m)
            nodes.append(_Node(
                e=home_enu[0], n=home_enu[1], u=alt_r,
                cid=it.cid, cnum=it.cnum,
                speed_mps=cur_spd, radius_m=mp.wp_radius_m, delay_s=0.0,
            ))
            break

        if it.cid == _CMD_NAV_TAKEOFF:
            if _valid_latlon(it.lat, it.lon):
                ee, nn = _project_enu(it.lat, it.lon, origin_lat, origin_lon)
            elif nodes:
                ee, nn = nodes[-1].e, nodes[-1].n
            else:
                ee, nn = home_enu
            alt_r = _resolve_alt_rel(it, home_alt_amsl, cur_alt)
            cur_alt = alt_r
            nodes.append(_Node(
                e=ee, n=nn, u=alt_r,
                cid=it.cid, cnum=it.cnum,
                speed_mps=cur_spd, radius_m=mp.wp_radius_m, delay_s=0.0,
            ))
            pos += 1
            continue

        if it.cid in (_CMD_NAV_WAYPOINT, _CMD_NAV_SPLINE_WP, _CMD_NAV_LAND,
                      _CMD_NAV_LOITER_UNLIM, _CMD_NAV_LOITER_TURNS, _CMD_NAV_LOITER_TIME):
            if _valid_latlon(it.lat, it.lon):
                ee, nn = _project_enu(it.lat, it.lon, origin_lat, origin_lon)
            elif nodes:
                ee, nn = nodes[-1].e, nodes[-1].n
            else:
                pos += 1
                continue
            alt_r = _resolve_alt_rel(it, home_alt_amsl, cur_alt)
            cur_alt = alt_r
            rad = float(it.p2) if (it.cid == _CMD_NAV_WAYPOINT and it.p2 > 0.1) else mp.wp_radius_m
            delay = float(it.p1) if (it.cid in (_CMD_NAV_WAYPOINT, _CMD_NAV_SPLINE_WP) and it.p1 > 0.0) else 0.0
            if it.cid in (_CMD_NAV_LOITER_UNLIM, _CMD_NAV_LOITER_TURNS, _CMD_NAV_LOITER_TIME, _CMD_NAV_LAND):
                delay = max(delay, 1.0)
            nodes.append(_Node(
                e=ee, n=nn, u=alt_r,
                cid=it.cid, cnum=it.cnum,
                speed_mps=cur_spd, radius_m=rad, delay_s=delay,
                is_spline=(it.cid == _CMD_NAV_SPLINE_WP),
            ))
            pos += 1
            continue

        pos += 1

    # 如果进入 AUTO 时飞机位于首个航点外侧（> 5 m），补上起飞/进入 AUTO 切入首航点的引导段
    if nodes and approach_start_enu is not None:
        d0 = math.hypot(nodes[0].e - approach_start_enu[0], nodes[0].n - approach_start_enu[1])
        if d0 > 5.0 and nodes[0].cid != _CMD_NAV_TAKEOFF:
            nodes.insert(0, _Node(
                e=approach_start_enu[0], n=approach_start_enu[1], u=approach_start_enu[2],
                cid=0, cnum=0, speed_mps=nodes[0].speed_mps,
                radius_m=mp.wp_radius_m, delay_s=0.0,
            ))

    # 去除连续重合点
    dedup: list[_Node] = []
    for nd in nodes:
        if not dedup:
            dedup.append(nd)
            continue
        prev = dedup[-1]
        if math.hypot(nd.e - prev.e, nd.n - prev.n) > 0.05 or abs(nd.u - prev.u) > 0.2:
            dedup.append(nd)
    laps = jump_executed + 1
    return dedup, raw_wps, laps


def _sample_corner_fillet(
    p_prev: np.ndarray,
    p_curr: np.ndarray,
    p_next: np.ndarray,
    nd: _Node,
    mp: MissionParams,
) -> tuple[np.ndarray, np.ndarray, list[np.ndarray]]:
    """计算 ArduCopter L-turn / S-curve 拐弯圆角。

    返回 ``(entry_pt, exit_pt, arc_points_between_entry_and_exit)``。
    - 停留航点（``delay_s > 0``）或近直线（偏转角 < 3°）：不切角，直达航点。
    - 普通飞越航点：按 ``WP_RADIUS_M``、``WP_SPD`` 与 ``WP_ACC_CNR`` 计算相切圆弧，
      确保轨迹切入航点接收圆（顶点偏移 ``δ <= R_wp``）且不超物理侧向加速度。
    """
    v1 = p_curr[:2] - p_prev[:2]
    v2 = p_next[:2] - p_curr[:2]
    l1 = float(np.hypot(v1[0], v1[1]))
    l2 = float(np.hypot(v2[0], v2[1]))
    if nd.delay_s > 0.0 or l1 < 0.5 or l2 < 0.5:
        return p_curr, p_curr, [p_curr]

    u1 = v1 / l1
    u2 = v2 / l2
    cos_a = float(np.clip(u1[0] * u2[0] + u1[1] * u2[1], -1.0, 1.0))
    alpha = math.acos(cos_a)  # 偏转角 (0..pi)，0=直行，pi/2=直角，pi=180°折返
    if alpha < math.radians(3.0) or alpha > math.radians(177.0):
        return p_curr, p_curr, [p_curr]

    half_a = 0.5 * alpha
    tan_h = math.tan(half_a)
    sec_m1 = (1.0 / max(math.cos(half_a), 1e-6)) - 1.0
    if tan_h <= 1e-6 or sec_m1 <= 1e-6:
        return p_curr, p_curr, [p_curr]

    r_wp = nd.radius_m / sec_m1
    r_leg = (0.45 * min(l1, l2)) / tan_h
    r_phys = (nd.speed_mps ** 2) / max(mp.accel_c_mps2, 0.1)
    r = min(r_wp, r_leg, r_phys)
    d = r * tan_h
    if d < 0.15 or r < 0.15:
        return p_curr, p_curr, [p_curr]

    # 切入点与切出点（含高程线性插值）
    f1 = d / l1
    f2 = d / l2
    p_in = p_curr - f1 * (p_curr - p_prev)
    p_out = p_curr + f2 * (p_next - p_curr)

    # 圆心：角平分线内侧
    cross = u1[0] * u2[1] - u1[1] * u2[0]
    if abs(cross) < 1e-9:
        return p_curr, p_curr, [p_curr]
    sign = 1.0 if cross > 0 else -1.0
    # 指向圆心的单位法向量（在切入点处垂直于 u1）
    n1 = np.array([-sign * u1[1], sign * u1[0]], dtype=np.float64)
    center = p_in[:2] + r * n1
    ang0 = math.atan2(p_in[1] - center[1], p_in[0] - center[0])
    ang1 = math.atan2(p_out[1] - center[1], p_out[0] - center[0])
    da = ang1 - ang0
    while da > math.pi:
        da -= 2.0 * math.pi
    while da < -math.pi:
        da += 2.0 * math.pi

    n_arc = max(4, min(16, int(math.ceil(abs(da) / math.radians(10.0))) + 1))
    arc_pts: list[np.ndarray] = []
    for k in range(n_arc + 1):
        frac = k / n_arc
        ang = ang0 + frac * da
        ex = center[0] + r * math.cos(ang)
        ny = center[1] + r * math.sin(ang)
        uz = p_in[2] + frac * (p_out[2] - p_in[2])
        arc_pts.append(np.array([ex, ny, uz], dtype=np.float64))
    return p_in, p_out, arc_pts


def _build_geometry_and_kinematics(
    nodes: Sequence[_Node],
    mp: MissionParams,
    t0: float,
    step_m: float = 2.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """把节点序列生成平滑三维几何（含圆角/样条）并推算运动学时间戳与速度。

    返回 ``(t, e, n, u, speed, seg_cum_dist)``。
    """
    if len(nodes) < 2:
        empty = np.empty(0, dtype=np.float64)
        return empty, empty, empty, empty, empty, empty

    pts = [np.array([nd.e, nd.n, nd.u], dtype=np.float64) for nd in nodes]
    m = len(pts)

    # 先为每个内角计算圆角切点
    corners: list[tuple[np.ndarray, np.ndarray, list[np.ndarray]]] = []
    corners.append((pts[0], pts[0], [pts[0]]))
    for i in range(1, m - 1):
        if nodes[i].is_spline:
            # 样条航点：经过 P_i，用温和 Catmull-Rom 段在后续直段生成
            corners.append((pts[i], pts[i], [pts[i]]))
        else:
            corners.append(_sample_corner_fillet(pts[i - 1], pts[i], pts[i + 1], nodes[i], mp))
    corners.append((pts[-1], pts[-1], [pts[-1]]))

    poly_e: list[float] = []
    poly_n: list[float] = []
    poly_u: list[float] = []
    poly_v_nom: list[float] = []
    poly_delay: list[float] = []

    def _push(pt: np.ndarray, v_nom: float, delay: float = 0.0) -> None:
        if poly_e and math.hypot(pt[0] - poly_e[-1], pt[1] - poly_n[-1]) < 1e-4 and abs(pt[2] - poly_u[-1]) < 1e-4:
            if delay > 0.0:
                poly_delay[-1] += delay
            return
        poly_e.append(float(pt[0]))
        poly_n.append(float(pt[1]))
        poly_u.append(float(pt[2]))
        poly_v_nom.append(float(v_nom))
        poly_delay.append(float(delay))

    for i in range(m):
        p_in, p_out, arc = corners[i]
        v_nom = nodes[i].speed_mps
        # 前一出口 → 当前入口（直段或 Catmull-Rom 样条段）
        if i > 0:
            prev_out = corners[i - 1][1]
            leg_v = nodes[i].speed_mps
            if nodes[i].is_spline or nodes[i - 1].is_spline:
                p0 = pts[max(0, i - 2)]
                p1 = pts[i - 1]
                p2 = pts[i]
                p3 = pts[min(m - 1, i + 1)]
                dist_12 = float(np.linalg.norm(p2 - p1))
                n_sub = max(6, min(40, int(math.ceil(dist_12 / max(step_m, 0.5)))))
                for k in range(1, n_sub + 1):
                    s = k / n_sub
                    s2 = s * s
                    s3 = s2 * s
                    pt = 0.5 * (
                        (2.0 * p1)
                        + (-p0 + p2) * s
                        + (2.0 * p0 - 5.0 * p1 + 4.0 * p2 - p3) * s2
                        + (-p0 + 3.0 * p1 - 3.0 * p2 + p3) * s3
                    )
                    _push(pt, leg_v)
            else:
                seg_vec = p_in - prev_out
                seg_len = float(np.linalg.norm(seg_vec))
                if seg_len > 1e-4:
                    n_sub = max(1, min(200, int(math.ceil(seg_len / max(step_m, 0.5)))))
                    for k in range(1, n_sub + 1):
                        pt = prev_out + (k / n_sub) * seg_vec
                        _push(pt, leg_v)
        # 当前节点圆弧（或顶点）
        for k, pt in enumerate(arc):
            dl = nodes[i].delay_s if (k == len(arc) // 2 and nodes[i].delay_s > 0.0) else 0.0
            _push(pt, v_nom, dl)

    e = np.asarray(poly_e, dtype=np.float64)
    n = np.asarray(poly_n, dtype=np.float64)
    u = np.asarray(poly_u, dtype=np.float64)
    v_nom_arr = np.asarray(poly_v_nom, dtype=np.float64)
    delays = np.asarray(poly_delay, dtype=np.float64)

    # 简单运动学时间戳（受巡航速度、爬升/下降速度与加减速约束）
    k_pts = e.size
    ds_xy = np.hypot(np.diff(e), np.diff(n))
    dz = np.diff(u)
    cum_xy = np.concatenate(([0.0], np.cumsum(ds_xy)))

    t = np.empty(k_pts, dtype=np.float64)
    spd = np.empty(k_pts, dtype=np.float64)
    t[0] = float(t0)
    spd[0] = 0.0
    v_cur = 0.0
    a_max = max(mp.accel_mps2, 0.2)
    for i in range(k_pts - 1):
        dxy = float(ds_xy[i])
        ddz = float(dz[i])
        v_tgt = float(v_nom_arr[i + 1])
        # 若前方不远有停留/终点，提前按 v^2 = 2*a*s 限制速度
        v_next = min(v_tgt, math.sqrt(v_cur * v_cur + 2.0 * a_max * max(dxy, 0.01)))
        v_eff = max(0.3, 0.5 * (v_cur + v_next))
        dt_xy = dxy / v_eff if dxy > 1e-6 else 0.0
        dt_z = (ddz / mp.speed_up_mps) if ddz > 1e-6 else ((-ddz / mp.speed_dn_mps) if ddz < -1e-6 else 0.0)
        dt = max(dt_xy, dt_z, 1e-3)
        t[i + 1] = t[i] + dt + float(delays[i + 1])
        spd[i + 1] = dxy / max(dt, 1e-6)
        v_cur = 0.0 if delays[i + 1] > 0.0 else v_next

    return t, e, n, u, spd, cum_xy


def _auto_mode_intervals(store: Any) -> list[tuple[float, float]]:
    """提取日志中所有 AUTO 模式时间段 [(t0, t1), ...]。"""
    out: list[tuple[float, float]] = []
    try:
        modes = store.modes() or []
    except Exception:
        return out
    for item in modes:
        if isinstance(item, (tuple, list)) and len(item) >= 3:
            a, b, m = float(item[0]), float(item[1]), str(item[2]).strip().upper()
        elif isinstance(item, dict):
            a = float(item.get("t0", math.nan))
            b = float(item.get("t1", math.nan))
            m = str(item.get("mode", "")).strip().upper()
        else:
            continue
        if m == "AUTO" and math.isfinite(a) and math.isfinite(b) and b > a:
            out.append((a, b))
    return out


def _approach_position_at(
    ref_track: Optional[TrackResult],
    t_auto0: Optional[float],
    origin_lat: float,
    origin_lon: float,
) -> Optional[tuple[float, float, float]]:
    if ref_track is None or t_auto0 is None or not math.isfinite(t_auto0):
        return None
    if not ref_track.has_geodetic or ref_track.n_points < 2:
        return None
    t = ref_track.t
    if t_auto0 < float(t[0]) - 5.0 or t_auto0 > float(t[-1]) + 5.0:
        return None
    lat = float(np.interp(t_auto0, t, ref_track.lat))
    lon = float(np.interp(t_auto0, t, ref_track.lon))
    if not _valid_latlon(lat, lon):
        return None
    ee, nn = _project_enu(lat, lon, origin_lat, origin_lon)
    uu = float(np.interp(t_auto0, t, ref_track.u)) if ref_track.u.size == t.size else 0.0
    if not math.isfinite(uu):
        uu = 0.0
    return (ee, nn, uu)


def build_mission_track(
    store: Any,
    ref_track: Optional[TrackResult] = None,
) -> Optional[TrackResult]:
    """根据日志中的 ``CMD`` 航点与航点参数推算「设定航线」``TrackResult``。

    若日志不含有效空间航点（如纯手动/悬停日志），返回 ``None``。
    """
    items = extract_cmd_items(store)
    if not items:
        return None

    params = store.params() if hasattr(store, "params") else {}
    mp = extract_mission_params(params)

    # 确定参考原点与 Home（优先 CMD[0] Home，再退回主轨迹 home/origin，再退回首个有效航点）
    home_item = next((it for it in items if it.cnum == 0 and _valid_latlon(it.lat, it.lon)), None)
    origin_lat = origin_lon = home_alt_amsl = math.nan
    if home_item is not None:
        origin_lat, origin_lon = float(home_item.lat), float(home_item.lon)
        if math.isfinite(home_item.alt):
            home_alt_amsl = float(home_item.alt)
    if not _valid_latlon(origin_lat, origin_lon) and ref_track is not None:
        for cand in (getattr(ref_track, "home", None), getattr(ref_track, "origin", None)):
            if cand and len(cand) >= 2 and _valid_latlon(float(cand[0]), float(cand[1])):
                origin_lat, origin_lon = float(cand[0]), float(cand[1])
                if len(cand) >= 3 and math.isfinite(float(cand[2])):
                    home_alt_amsl = float(cand[2])
                break
    if not _valid_latlon(origin_lat, origin_lon):
        first_wp = next((it for it in items if it.cnum > 0 and _valid_latlon(it.lat, it.lon)), None)
        if first_wp is None:
            return None
        origin_lat, origin_lon = float(first_wp.lat), float(first_wp.lon)
        if math.isfinite(first_wp.alt):
            home_alt_amsl = float(first_wp.alt)

    home_enu = (0.0, 0.0)
    auto_intervals = _auto_mode_intervals(store)
    t_auto0 = auto_intervals[0][0] if auto_intervals else (
        float(ref_track.t[0]) if (ref_track is not None and ref_track.n_points) else 0.0
    )
    approach_enu = _approach_position_at(ref_track, auto_intervals[0][0] if auto_intervals else None,
                                         origin_lat, origin_lon)
    inf_jumps = _infer_infinite_jump_count(store)

    # 1. 完整展开（含 DO_JUMP 圈数）以算总设定里程与运动学时间线
    full_nodes, raw_wps, laps = _unroll_mission(
        items, mp, origin_lat, origin_lon, home_alt_amsl, home_enu, approach_enu,
        infinite_jumps=inf_jumps,
    )
    if len(full_nodes) < 2:
        return None

    t_full, e_full, n_full, u_full, spd_full, cum_full = _build_geometry_and_kinematics(
        full_nodes, mp, t_auto0, step_m=2.0
    )
    if e_full.size < 2:
        return None
    planned_dist_m = float(cum_full[-1])

    # 2. 去重几何折线（用于 2D/3D 清晰绘制与 XTE 快速向量化计算，避免 99 圈重复描 99 遍同一条线）
    geom_nodes = full_nodes
    if laps > 2:
        # 最多保留 2 圈即可涵盖「进入首航点 + 完整闭环 + 跳转回第一航点的转角」
        geom_nodes, _, _ = _unroll_mission(
            items, mp, origin_lat, origin_lon, home_alt_amsl, home_enu, approach_enu,
            infinite_jumps=1,
        )
        # 若 DO_JUMP 指定有限圈数 > 2，手动截断到第 2 圈结束（仍覆盖全部唯一边与拐角）
        if len(geom_nodes) > len(raw_wps) * 2 + 2:
            geom_nodes = geom_nodes[: len(raw_wps) * 2 + 2]

    t_g, e_g, n_g, u_g, spd_g, cum_g = _build_geometry_and_kinematics(
        geom_nodes, mp, t_auto0, step_m=2.0
    )
    if e_g.size < 2:
        t_g, e_g, n_g, u_g, spd_g, cum_g = t_full, e_full, n_full, u_full, spd_full, cum_full

    lat_g, lon_g = _enu_to_latlon_np(e_g, n_g, origin_lat, origin_lon)
    alt_g = u_g.copy()

    summary = (
        f"{len(raw_wps)} 航点"
        + (f" · {laps} 圈" if laps > 1 else "")
        + f" · {mp.speed_param_name}={mp.speed_mps:.1f}m/s"
        + f" · {mp.radius_param_name}={mp.wp_radius_m:.1f}m"
        + f" · WP_ACC={mp.accel_mps2:.1f}m/s²"
    )

    mission_info = {
        "is_mission": True,
        "wp_count": len(raw_wps),
        "laps": int(laps),
        "planned_distance_m": planned_dist_m,
        "geom_distance_m": float(cum_g[-1]),
        "planned_duration_s": float(t_full[-1] - t_full[0]) if t_full.size >= 2 else 0.0,
        "auto_intervals": [(float(a), float(b)) for a, b in auto_intervals],
        "params": mp.as_dict(),
        "waypoints": raw_wps,
        "summary": summary,
    }

    tr = TrackResult(
        kind="geodetic",
        t=t_g,
        lat=lat_g,
        lon=lon_g,
        alt=alt_g,
        e=e_g,
        n=n_g,
        u=u_g,
        speed=spd_g,
        src=np.zeros(e_g.size, dtype=np.int8),
        src_names=["CMD"],
        origin=(origin_lat, origin_lon, home_alt_amsl if math.isfinite(home_alt_amsl) else 0.0),
        home=(origin_lat, origin_lon, home_alt_amsl if math.isfinite(home_alt_amsl) else 0.0),
        distance=planned_dist_m,
        max_speed=float(np.nanmax(spd_g)) if spd_g.size else mp.speed_mps,
        note=f"由航点与参数推算（{summary}）",
        key=MISSION_KEY,
        label=MISSION_LABEL,
        mission_info=mission_info,
    )
    return tr


__all__ = [
    "MISSION_KEY",
    "MISSION_LABEL",
    "MissionParams",
    "CmdItem",
    "extract_mission_params",
    "extract_cmd_items",
    "build_mission_track",
]
