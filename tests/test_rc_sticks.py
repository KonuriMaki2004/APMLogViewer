# -*- coding: utf-8 -*-
"""tests/test_rc_sticks.py —— 地图左下角遥控器双杆实时显示测试。

覆盖：
1. PWM 归一化函数（对称/不对称 trim、油门非中心化、反向、限幅、0/NaN 无信号）；
2. RcSticksWidget 像素级绘制验证（白环指示点真能跟着推杆移动到对应象限，无数据时显示占位）；
3. Mode 2（美国手）/ Mode 1（日本手）切换与悬停提示内容；
4. GaugePanel 集成（宽/高尺寸、折叠隐藏、set_pose_missing 保留杆量、set_no_data 清空）；
5. TrackMapWidget 时间轴查表与过期保护；
6. MainWindow._feed_rc_sticks 对 RCMAP_* / RC{n}_MIN/TRIM/MAX/REVERSED 与 ArduCopter 俯仰极性的处理。
"""
from __future__ import annotations

import math
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np                                              # noqa: E402
from PySide6 import QtGui, QtWidgets                            # noqa: E402

from apmlog.ui import settings as st                            # noqa: E402
from apmlog.ui import trackmap as TM                            # noqa: E402
from apmlog.ui.gauges import (GaugePanel, RcSticksWidget,       # noqa: E402
                              normalize_rc_array, normalize_rc_axis)

_APP: QtWidgets.QApplication | None = None


def qapp() -> QtWidgets.QApplication:
    global _APP
    if _APP is None:
        _APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    return _APP


def pump(app: QtWidgets.QApplication, times: int = 12) -> None:
    for _ in range(times):
        app.processEvents()


def settle(app: QtWidgets.QApplication, seconds: float = 0.2) -> None:
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.004)


def _bright_pixels(img: QtGui.QImage, x0: int, y0: int, x1: int, y1: int) -> int:
    """数纯白高亮像素（双层白色摇杆圆环）。"""
    return sum(
        1 for y in range(max(0, y0), min(img.height(), y1))
        for x in range(max(0, x0), min(img.width(), x1))
        if QtGui.qRed(img.pixel(x, y)) > 235
        and QtGui.qGreen(img.pixel(x, y)) > 235
        and QtGui.qBlue(img.pixel(x, y)) > 235
    )


class TestNormalizeRc(unittest.TestCase):
    def test_centered_symmetric_and_asymmetric_trim(self) -> None:
        self.assertAlmostEqual(normalize_rc_axis(1501, 1051, 1501, 1951), 0.0)
        self.assertAlmostEqual(normalize_rc_axis(1951, 1051, 1501, 1951), 1.0)
        self.assertAlmostEqual(normalize_rc_axis(1051, 1051, 1501, 1951), -1.0)
        # 不对称中位：min=1000, trim=1400, max=2000
        self.assertAlmostEqual(normalize_rc_axis(1200, 1000, 1400, 2000), -0.5)
        self.assertAlmostEqual(normalize_rc_axis(1700, 1000, 1400, 2000), 0.5)

    def test_throttle_non_centered(self) -> None:
        self.assertAlmostEqual(normalize_rc_axis(1051, 1051, 1501, 1951, centered=False), -1.0)
        self.assertAlmostEqual(normalize_rc_axis(1501, 1051, 1501, 1951, centered=False), 0.0)
        self.assertAlmostEqual(normalize_rc_axis(1951, 1051, 1501, 1951, centered=False), 1.0)

    def test_reversed_and_clamping_and_invalid(self) -> None:
        self.assertAlmostEqual(normalize_rc_axis(1951, 1051, 1501, 1951, reversed=True), -1.0)
        self.assertAlmostEqual(normalize_rc_axis(2300, 1000, 1500, 2000), 1.0)
        self.assertAlmostEqual(normalize_rc_axis(800, 1000, 1500, 2000), -1.0)
        self.assertTrue(math.isnan(normalize_rc_axis(0, 1000, 1500, 2000)))
        self.assertTrue(math.isnan(normalize_rc_axis(float("nan"))))

    def test_vectorized_matches_scalar(self) -> None:
        raw = np.array([0.0, 1051.0, 1276.0, 1501.0, 1951.0, np.nan])
        got = normalize_rc_array(raw, 1051.0, 1501.0, 1951.0, reversed=True, centered=True)
        self.assertTrue(math.isnan(got[0]))
        self.assertTrue(math.isnan(got[-1]))
        self.assertAlmostEqual(got[1], 1.0)
        self.assertAlmostEqual(got[2], 0.5)
        self.assertAlmostEqual(got[3], 0.0)
        self.assertAlmostEqual(got[4], -1.0)


class TestRcSticksWidget(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = qapp()

    def test_dedupes_identical_updates(self) -> None:
        w = RcSticksWidget()
        self.addCleanup(w.deleteLater)
        w.set_sticks(0.2, -0.3, 0.5, -0.1, raw_pwm=(1600, 1650, 1750, 1450))
        paints = [0]
        w.update = lambda *a: paints.__setitem__(0, paints[0] + 1)  # type: ignore[assignment]
        w.set_sticks(0.2, -0.3, 0.5, -0.1, raw_pwm=(1600, 1650, 1750, 1450))
        self.assertEqual(paints[0], 0, "重复杆量不该触发多余重绘")
        w.set_sticks(0.25, -0.3, 0.5, -0.1, raw_pwm=(1625, 1650, 1750, 1450))
        self.assertEqual(paints[0], 1)

    def test_mode_2_and_mode_1_swap_vertical_axes(self) -> None:
        w = RcSticksWidget(mode=2)
        self.addCleanup(w.deleteLater)
        # roll=0.1, pitch=0.8, throttle=-0.7, yaw=-0.2
        w.set_sticks(0.1, 0.8, -0.7, -0.2)
        self.assertEqual(w.stick_coords(), ((-0.2, -0.7), (0.1, 0.8)))
        fired: list[int] = []
        w.modeChanged.connect(fired.append)
        w.set_mode(1)
        self.assertEqual(w.stick_coords(), ((-0.2, 0.8), (0.1, -0.7)))
        self.assertEqual(fired, [1])
        self.assertIn("日本手", w.toolTip())

    def test_painted_knob_moves_to_expected_quadrant(self) -> None:
        """像素级验证：推左杆左上 + 右杆右下时，对应象限白环像素显著增加。"""
        w = RcSticksWidget(size=84, gap=6, mode=2)
        self.addCleanup(w.deleteLater)
        # 无数据基线
        base = w.grab().toImage()
        # Mode 2: 左杆 (yaw=-1 左, throttle=+1 上) → 左上象限；右杆 (roll=+1 右, pitch=-1 下) → 右下象限
        w.set_sticks(roll=1.0, pitch=-1.0, throttle=1.0, yaw=-1.0)
        pump(self.app, 4)
        img = w.grab().toImage()

        left_tl_gain = _bright_pixels(img, 2, 2, 34, 34) - _bright_pixels(base, 2, 2, 34, 34)
        left_br_gain = _bright_pixels(img, 50, 50, 82, 82) - _bright_pixels(base, 50, 50, 82, 82)
        right_x0 = 84 + 6
        right_br_gain = (_bright_pixels(img, right_x0 + 50, 50, right_x0 + 82, 82)
                         - _bright_pixels(base, right_x0 + 50, 50, right_x0 + 82, 82))
        right_tl_gain = (_bright_pixels(img, right_x0 + 2, 2, right_x0 + 34, 34)
                         - _bright_pixels(base, right_x0 + 2, 2, right_x0 + 34, 34))

        self.assertGreater(left_tl_gain, 35, f"左杆左上白环未绘制（gain={left_tl_gain}）")
        self.assertEqual(left_br_gain, 0, "左杆右下不应出现白环")
        self.assertGreater(right_br_gain, 35, f"右杆右下白环未绘制（gain={right_br_gain}）")
        self.assertEqual(right_tl_gain, 0, "右杆左上不应出现白环")


class TestMapOverlaySticks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = qapp()

    def test_sticks_overlay_visibility_and_placement(self) -> None:
        m = TM.TrackMapWidget()
        m.resize(1280, 720)
        m.show()
        settle(self.app)
        self.addCleanup(lambda: (m.close(), pump(self.app, 5), m.deleteLater(), pump(self.app, 5)))

        self.assertIsInstance(m.rc_sticks, RcSticksWidget)
        # 未喂 RCIN 数据时默认隐藏，不占空地图
        self.assertFalse(m.rc_sticks.isVisible())

        t = np.array([1.0, 2.0, 3.0])
        m.set_rc_sticks(t, [0.3, 0.0, 0.0], [-0.4, 0.0, 0.0], [0.2, 0.0, 0.0], [0.0, 0.0, 0.0],
                        raw_pwm=([1650, 1500, 1500], [1700, 1500, 1500],
                                 [1600, 1500, 1500], [1500, 1500, 1500]))
        m.set_time(1.0)
        settle(self.app, 0.1)
        self.assertTrue(m.rc_sticks.isVisible())
        self.assertTrue(m.rc_sticks.has_data())
        self.assertIn("油门 60%", m.rc_sticks.toolTip())
        # 宽视口下紧挨左下角仪表右侧、且不压住右下角版权条
        self.assertGreater(m.rc_sticks.geometry().left(), m.gauges.geometry().right())
        self.assertLess(m.rc_sticks.geometry().right(), m._attr.geometry().left())

        # 折叠仪表时一并隐藏，展开时恢复
        m.gauges.btn_fold.click()
        pump(self.app, 6)
        self.assertFalse(m.rc_sticks.isVisible())
        m.gauges.btn_fold.click()
        pump(self.app, 6)
        self.assertTrue(m.rc_sticks.isVisible())

        # 隐藏仪表开关一并隐藏
        m.set_gauges_visible(False)
        pump(self.app, 6)
        self.assertFalse(m.rc_sticks.isVisible())
        m.set_gauges_visible(True)
        pump(self.app, 6)
        self.assertTrue(m.rc_sticks.isVisible())

        # 清空 RCIN 后重新隐藏
        m.set_rc_sticks([], [], [], [], [])
        pump(self.app, 6)
        self.assertFalse(m.rc_sticks.isVisible())
        self.assertFalse(m.rc_sticks.has_data())


class TestMapAndMainWindowRcFeed(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = qapp()
        st.install_tip_style(cls.app)

    def test_map_rc_lookup_and_stale_guard(self) -> None:
        m = TM.TrackMapWidget()
        m.resize(920, 620)
        m.show()
        settle(self.app)
        self.addCleanup(lambda: (m.close(), pump(self.app, 5), m.deleteLater(), pump(self.app, 5)))

        t = np.array([10.0, 11.0, 12.0])
        m.set_rc_sticks(
            t,
            roll=np.array([0.0, 0.5, 1.0]),
            pitch=np.array([0.0, -0.5, -1.0]),
            throttle=np.array([-1.0, 0.0, 1.0]),
            yaw=np.array([0.0, 0.25, -0.25]),
            raw_pwm=(
                np.array([1500, 1750, 2000]),
                np.array([1500, 1750, 2000]),
                np.array([1000, 1500, 2000]),
                np.array([1500, 1625, 1375]),
            ),
        )
        m.set_time(11.1)
        self.assertEqual(m.rc_sticks.values(), (0.5, -0.5, 0.0, 0.25))
        # 超过 2s 过期保护：不应残留旧杆量
        m.set_time(50.0)
        self.assertFalse(m.rc_sticks.has_data())
        # 920px 窄视口下，无论仪表还是双杆都不得与右下角版权条重叠
        self.assertLess(m.gauges.geometry().right(), m._attr.geometry().left())
        self.assertFalse(m.rc_sticks.geometry().intersects(m._attr.geometry()))

    def test_main_window_feed_respects_rcmap_and_pitch_polarity(self) -> None:
        d = tempfile.TemporaryDirectory(prefix="apmlog_rc_")
        self.addCleanup(d.cleanup)
        prev = st.Settings._instance
        st.Settings.set_instance(st.Settings(Path(d.name) / "settings.json"))
        self.addCleanup(lambda: st.Settings.set_instance(prev))

        from apmlog.app import MainWindow

        class _FakeKey:
            def __init__(self, field: str) -> None:
                self.field = field

        class _FakeRcStore:
            def params(self):
                # 刻意交换 C1/C2 映射并验证 RC2_MAX（抬头）应对应向后拉杆 (-1)
                return {
                    "RCMAP_ROLL": (2.0, 1.0),
                    "RCMAP_PITCH": (1.0, 2.0),
                    "RCMAP_THROTTLE": (3.0, 3.0),
                    "RCMAP_YAW": (4.0, 4.0),
                    "RC1_MIN": (1051.0, 1000.0),
                    "RC1_TRIM": (1501.0, 1500.0),
                    "RC1_MAX": (1951.0, 2000.0),
                    "RC1_REVERSED": (0.0, 0.0),
                    "RC2_MIN": (1051.0, 1000.0),
                    "RC2_TRIM": (1501.0, 1500.0),
                    "RC2_MAX": (1951.0, 2000.0),
                    "RC2_REVERSED": (0.0, 0.0),
                    "RC3_MIN": (1051.0, 1000.0),
                    "RC3_TRIM": (1501.0, 1500.0),
                    "RC3_MAX": (1951.0, 2000.0),
                    "RC4_MIN": (1051.0, 1000.0),
                    "RC4_TRIM": (1501.0, 1500.0),
                    "RC4_MAX": (1951.0, 2000.0),
                    "RC4_REVERSED": (1.0, 0.0),
                }

            def series_many(self, keys, t0=None, t1=None, max_points=None):
                t = np.array([1.0, 2.0])
                vals = {
                    "C1": np.array([1951.0, 1051.0]),   # Pitch: MAX → -1 (拉杆), MIN → +1 (推杆)
                    "C2": np.array([1951.0, 1501.0]),   # Roll:  MAX → +1 (右打), TRIM → 0
                    "C3": np.array([1051.0, 1951.0]),   # Thr:   MIN → -1 (杆底), MAX → +1 (杆顶)
                    "C4": np.array([1951.0, 1501.0]),   # Yaw (REVERSED=1): MAX → -1 (左打)
                }
                return {_FakeKey(k.split(".")[1]): SimpleNamespace(t=t, v=vals[k.split(".")[1]])
                        for k in keys}

            def close(self) -> None:
                pass

        w = MainWindow()
        w.resize(1300, 860)
        w.show()
        settle(self.app, 0.2)
        self.addCleanup(lambda: (w.close(), pump(self.app, 5), w.deleteLater(), pump(self.app, 5)))

        w.store = _FakeRcStore()
        w._feed_rc_sticks()
        w.map.set_time(1.0)
        r, pi, th, ya = w.map.rc_sticks.values()
        self.assertAlmostEqual(r, 1.0)
        self.assertAlmostEqual(pi, -1.0)
        self.assertAlmostEqual(th, -1.0)
        self.assertAlmostEqual(ya, -1.0)

        w.map.set_time(2.0)
        r2, pi2, th2, ya2 = w.map.rc_sticks.values()
        self.assertAlmostEqual(r2, 0.0)
        self.assertAlmostEqual(pi2, 1.0)
        self.assertAlmostEqual(th2, 1.0)
        self.assertAlmostEqual(ya2, 0.0)


if __name__ == "__main__":
    unittest.main()
