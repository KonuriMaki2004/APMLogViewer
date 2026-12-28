# -*- coding: utf-8 -*-
"""设定航线（MISSION）推算与实机偏航对比（XTE）单元 + 真实 VIO 日志测试。"""
from __future__ import annotations

import math
import os
from pathlib import Path

import numpy as np
import pytest

from apmlog.core.mission import (
    MISSION_KEY,
    MISSION_LABEL,
    build_mission_track,
    extract_mission_params,
)
from apmlog.core.model import ChannelKey, Series, TrackResult
from apmlog.core.store import LogStore
from apmlog.core.trackdiff import compare


class _FakeStore:
    def __init__(self, cmd_cols: dict[str, list[float]], params: dict, modes: list) -> None:
        self._cmd = cmd_cols
        self._params = params
        self._modes = modes

    def types(self) -> list[str]:
        return ["CMD"] if self._cmd else []

    def series(self, key: str, max_points=None) -> Series:
        field = key.split(".", 1)[1]
        if field not in self._cmd:
            raise KeyError(key)
        vals = np.asarray(self._cmd[field], dtype=np.float64)
        t = np.arange(vals.size, dtype=np.float64) * 0.01
        return Series(ChannelKey.parse(key), t, vals)

    def params(self) -> dict:
        return self._params

    def modes(self) -> list:
        return self._modes

    def events(self, **_kw) -> list:
        return []


def test_extract_mission_params_46_and_47() -> None:
    p47 = extract_mission_params({
        "WP_SPD": (8.0, 10.0),
        "WP_RADIUS_M": (3.0, 2.0),
        "WP_ACC": (2.0, 2.5),
        "WP_ACC_CNR": (0.0, 0.0),
    })
    assert p47.speed_mps == 8.0
    assert p47.wp_radius_m == 3.0
    assert p47.accel_mps2 == 2.0
    assert p47.accel_c_mps2 == 4.0  # 0 -> 2 * WP_ACC

    p46 = extract_mission_params({
        "WPNAV_SPEED": (600.0, 1000.0),
        "WPNAV_RADIUS": (150.0, 200.0),
        "WPNAV_ACCEL": (150.0, 250.0),
        "WPNAV_ACCEL_C": (400.0, 0.0),
    })
    assert p46.speed_mps == 6.0
    assert p46.wp_radius_m == 1.5
    assert p46.accel_mps2 == 1.5
    assert p46.accel_c_mps2 == 4.0


def test_corner_rounding_and_xte_comparison() -> None:
    """矩形 4 航点 + DO_JUMP 2 圈，验证拐弯圆角受 WP_RADIUS_M 约束且实机平移 2.0m 偏航距准确。"""
    lat0, lon0 = 39.0, 117.0
    kx = 111320.0 * math.cos(math.radians(lat0))
    ky = 110574.0

    def _ll(e: float, n: float) -> tuple[float, float]:
        return lat0 + n / ky, lon0 + e / kx

    # 100m x 100m 正方形航线 + DO_JUMP 回 WP1 重复 1 次（共 2 圈）
    pts_enu = [(0.0, 0.0), (0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]
    lats = [_ll(e, n)[0] for e, n in pts_enu] + [0.0]
    lons = [_ll(e, n)[1] for e, n in pts_enu] + [0.0]
    cmd_cols = {
        "CNum": [0, 1, 2, 3, 4, 5],
        "CId": [16, 16, 16, 16, 16, 177],
        "Frame": [0, 3, 3, 3, 3, 3],
        "Prm1": [0, 0, 0, 0, 0, 1],
        "Prm2": [0, 0, 0, 0, 0, 1],
        "Prm3": [0, 0, 0, 0, 0, 0],
        "Prm4": [0, 0, 0, 0, 0, 0],
        "Lat": lats,
        "Lng": lons,
        "Alt": [0, 30, 30, 30, 30, 0],
    }
    st = _FakeStore(
        cmd_cols,
        {"WP_SPD": (10.0, 10.0), "WP_RADIUS_M": (2.0, 2.0), "WP_ACC": (2.5, 2.5)},
        [(10.0, 120.0, "AUTO")],
    )
    m_tr = build_mission_track(st)
    assert m_tr is not None
    assert m_tr.key == MISSION_KEY
    assert m_tr.label == MISSION_LABEL
    assert m_tr.mission_info["laps"] == 2
    assert m_tr.mission_info["wp_count"] == 4
    # 2 圈正方形周长 400*2=800m，圆角微缩后应在 700..800m 之间
    assert 650.0 < m_tr.distance < 800.0

    # 构造一条紧贴设定航线南边（y=0, x=20..80）向南偏移 2.5m 的实机轨迹
    t_real = np.linspace(15.0, 45.0, 150)
    e_real = np.linspace(20.0, 80.0, 150)
    n_real = np.full(150, -2.5)
    lat_r = lat0 + n_real / ky
    lon_r = lon0 + e_real / kx
    real_tr = TrackResult(
        kind="geodetic", t=t_real, lat=lat_r, lon=lon_r, alt=np.full(150, 30.0),
        e=e_real, n=n_real, u=np.full(150, 30.0), speed=np.full(150, 2.0),
        src=np.zeros(150, dtype=np.int8), key="GPS#0", label="原始 GNSS (GPS1)",
    )
    diff = compare(real_tr, m_tr)
    assert diff.ok
    assert diff.mode == "xte"
    assert diff.scope == "AUTO 航段"
    assert abs(diff.mean - 2.5) < 0.05
    assert abs(diff.max - 2.5) < 0.05


def test_real_vio_log_legend_and_diff_ui() -> None:
    env_path = os.environ.get("APMLOG_TEST_MISSION_BIN", "").strip()
    log_path = Path(env_path) if env_path else None
    if log_path is None or not log_path.is_file():
        pytest.skip("未配置 APMLOG_TEST_MISSION_BIN 实机日志，跳过真机用例")

    from PySide6 import QtWidgets
    from apmlog.ui.trackmap import TrackMapWidget

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(["pytest"])
    st = LogStore.open(str(log_path))
    trs = st.tracks()
    keys = [tr.key for tr in trs]
    assert "MISSION" in keys
    assert keys[0] != "MISSION"  # 主轨迹仍是真实传感器

    mp = TrackMapWidget()
    mp.resize(1100, 700)
    mp.show()
    mp.set_tracks(trs)
    app.processEvents()

    assert "MISSION" in mp.legend.keys()
    # 模拟用户勾选 GPS#0 + MISSION 对比
    mp.legend.set_visible(["GPS#0", "MISSION"])
    mp._on_legend(["GPS#0", "MISSION"])
    app.processEvents()

    assert mp.diff.isVisible()
    d = mp._diff_cache.get(("GPS#0", "MISSION"))
    assert d is not None and d.ok and d.mode == "xte"
    assert 0.5 < d.mean < 10.0
    mp.close()
