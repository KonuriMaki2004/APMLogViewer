# -*- coding: utf-8 -*-
"""tests/test_map3d_dem.py —— 阶段 2：DEM 地形、贴地锚定、RFND/TERR 剖面与设置解禁。

offscreen 无 OpenGL 上下文，所以这里验证的是**可计算的几何/解码/取数逻辑**与
降级路径；真实地形渲染仍需在有 GL 的桌面复核。
"""
from __future__ import annotations

import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np                                            # noqa: E402
from PySide6 import QtCore, QtGui, QtWidgets                  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apmlog.app import radar_profile_from_store                # noqa: E402
from apmlog.core.model import TrackResult                      # noqa: E402
from apmlog.ui import _dem                                     # noqa: E402
from apmlog.ui import _tilemath as tm                          # noqa: E402
from apmlog.ui import settings as st                           # noqa: E402
from apmlog.ui.trackmap3d import (MODE_GEODETIC, TrackMap3DView)  # noqa: E402

APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])


def pump(ms: int = 120) -> None:
    end = QtCore.QElapsedTimer()
    end.start()
    while end.elapsed() < ms:
        APP.processEvents()
        QtCore.QThread.msleep(10)


def img_with(pixels: list[list[tuple[int, int, int]]]) -> QtGui.QImage:
    h, w = len(pixels), len(pixels[0])
    img = QtGui.QImage(w, h, QtGui.QImage.Format.Format_RGBA8888)
    for y, row in enumerate(pixels):
        for x, (r, g, b) in enumerate(row):
            img.setPixelColor(x, y, QtGui.QColor(r, g, b))
    return img


def bbox_point(cov: _dem.DemCoverage, dx: float, dy: float) -> tuple[float, float]:
    """DEM 覆盖块内 (dx,dy) 像素处对应的 (lat, lon)。"""
    n = 256.0 * (1 << cov.z)
    px = cov.x0 * 256 + dx
    py = cov.y0 * 256 + dy
    return (tm.mercatorY_toLat(py / n), px / n * 360.0 - 180.0)


class TestDemDecode(unittest.TestCase):
    def test_terrarium_rgb_formula(self):
        img = img_with([[(128, 64, 128), (100, 0, 0)]])
        h = _dem.decode_terrarium_image(img)
        self.assertEqual(h.shape, (1, 2))
        self.assertAlmostEqual(float(h[0, 0]), 64.5, places=3)
        self.assertAlmostEqual(float(h[0, 1]), -7168.0, places=3)

    def test_decode_bytes_and_null_safety(self):
        img = img_with([[(128, 0, 0)]])
        buf = QtCore.QBuffer()
        buf.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
        self.assertTrue(img.save(buf, "PNG"))
        data = bytes(buf.data())
        buf.close()
        h = _dem.decode_terrarium_bytes(data)
        self.assertEqual(h.shape, (1, 1))
        self.assertAlmostEqual(float(h[0, 0]), 0.0, places=3)
        self.assertEqual(_dem.decode_terrarium_bytes(b"not a png").size, 0)
        self.assertEqual(_dem.decode_terrarium_image(QtGui.QImage()).size, 0)

    def test_dem_range_respects_tile_budget(self):
        cov = _dem.dem_range_for_bbox(38.961, 38.966, 117.310, 117.316, max_tiles=36)
        self.assertLessEqual(cov.cols * cov.rows, 36)
        self.assertGreaterEqual(cov.z, 1)
        self.assertLessEqual(cov.z, _dem.DEM_MAX_ZOOM)
        self.assertGreater(cov.cols, 0)
        self.assertGreater(cov.rows, 0)

    def test_sample_height_bilinear(self):
        cov = _dem.DemCoverage(z=12, x0=3000, y0=1500, cols=1, rows=1)
        h = np.zeros((256, 256), dtype=np.float32)
        h[:, :] = np.arange(256, dtype=np.float32)[None, :]
        lat, lon = bbox_point(cov, 10.5, 20.5)
        self.assertAlmostEqual(_dem.sample_height(h, cov, lat, lon), 10.5, places=3)
        self.assertTrue(math.isnan(_dem.sample_height(h, cov, 89.0, 179.0)),
                        "覆盖范围外必须返回 NaN")
        self.assertTrue(math.isnan(_dem.sample_height(None, None, lat, lon)))

    def test_pick_reference_anchor_and_median(self):
        cov = _dem.DemCoverage(z=12, x0=3000, y0=1500, cols=1, rows=1)
        h = np.full((256, 256), 50.0, dtype=np.float32)
        h[:, 128:] = 150.0
        home = bbox_point(cov, 20, 20)           # 左半 → 50
        self.assertAlmostEqual(_dem.pick_reference(h, cov, home, True), 50.0, places=3)
        self.assertAlmostEqual(_dem.pick_reference(h, cov, home, False), 50.0,
                               delta=60.0, msg="不锚定时取中位数，允许两侧地形")
        self.assertEqual(_dem.pick_reference(None, None, home, True), 0.0)

    def test_terrain_relief_exaggeration_and_offset(self):
        cov = _dem.DemCoverage(z=12, x0=3000, y0=1500, cols=1, rows=1)
        h = np.full((256, 256), 110.0, dtype=np.float32)
        lat, lon = bbox_point(cov, 10, 10)
        self.assertAlmostEqual(_dem.terrain_relief(h, cov, lat, lon, 100.0, 2.0, 3.0),
                               23.0, places=3)
        self.assertAlmostEqual(_dem.terrain_relief(h, cov, lat, lon, 110.0, 3.0, -1.0),
                               -1.0, places=3)
        self.assertEqual(_dem.terrain_relief(None, None, lat, lon, 0.0, 2.0, 1.0), 0.0)

    def test_offline_dem_store_never_raises(self):
        tmp = tempfile.TemporaryDirectory(prefix="apmlog_dem_")
        self.addCleanup(tmp.cleanup)
        store = _dem.DemStore(cache_dir=str(Path(tmp.name) / "dem"))
        try:
            store.set_online(False)
            self.assertIsNone(store.cached(12, 1, 1))
            self.assertIsNone(store.request(12, 1, 1))
            self.assertIn("failed", store.stats)
            self.assertEqual(store.source.name, _dem.DEM_SOURCE_NAME)
            store.set_url("https://example.com/{z}/{x}/{y}.png")
            self.assertEqual(store.url_template, "https://example.com/{z}/{x}/{y}.png")
            store.set_url("bad-url")             # 无占位符 → 回默认
            self.assertEqual(store.url_template, _dem.DEFAULT_DEM_URL)
        finally:
            store.shutdown()
            store.shutdown()                     # 可重复


class _FakeSeries:
    def __init__(self, t, v):
        self.t = np.asarray(t, dtype=np.float64)
        self.v = np.asarray(v, dtype=np.float64)


class _FakeStore:
    def __init__(self, tr, series):
        self._tr = tr
        self._series = dict(series)

    def track(self):
        return self._tr

    def series(self, key, max_points=6000):
        if key not in self._series:
            raise KeyError(key)
        return self._series[key]


def local_track(n: int = 61) -> TrackResult:
    t = np.linspace(0.0, 60.0, n)
    u = t / 3.0
    return TrackResult(kind="local", t=t, alt=u, e=t * 2.0, n=t, u=u,
                       speed=np.full(n, 3.0), home=(38.96, 117.31, 500.0))


class TestRadarExtraction(unittest.TestCase):
    def test_rfnd_agl(self):
        tr = local_track()
        s = _FakeSeries(tr.t, np.full(tr.t.size, 10.0))
        t, g, label = radar_profile_from_store(_FakeStore(tr, {"RFND.Dist": s}))
        self.assertEqual(label, "RFND.Dist")
        self.assertEqual(t.size, tr.t.size)
        np.testing.assert_allclose(g, tr.u - 10.0)

    def test_terr_absolute_altitude_uses_home(self):
        tr = local_track()
        s = _FakeSeries(tr.t, np.full(tr.t.size, 510.0))
        t, g, label = radar_profile_from_store(_FakeStore(tr, {"TERR.Alt": s}))
        self.assertEqual(label, "TERR.Alt")
        np.testing.assert_allclose(g, np.full(tr.t.size, 10.0))

    def test_terr_agl_height(self):
        tr = local_track()
        s = _FakeSeries(tr.t, np.full(tr.t.size, 5.0))
        _t, g, label = radar_profile_from_store(_FakeStore(tr, {"TERR.Height": s}))
        self.assertEqual(label, "TERR.Height")
        np.testing.assert_allclose(g, tr.u - 5.0)

    def test_bad_points_are_dropped_and_missing_returns_empty(self):
        tr = local_track()
        v = np.full(tr.t.size, 10.0)
        v[:3] = -1.0
        v[3:5] = 9999.0
        t, g, label = radar_profile_from_store(
            _FakeStore(tr, {"RFND.Dist": _FakeSeries(tr.t, v)}))
        self.assertEqual(label, "RFND.Dist")
        self.assertEqual(t.size, tr.t.size - 5)
        self.assertTrue(np.isfinite(g).all())
        e_t, e_g, e_l = radar_profile_from_store(_FakeStore(tr, {}))
        self.assertEqual((e_t.size, e_g.size, e_l), (0, 0, ""))
        self.assertEqual(radar_profile_from_store(None)[0].size, 0)


class TestTerrainViewIntegration(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory(prefix="apmlog_terrain_")
        self.addCleanup(self._dir.cleanup)
        self.view = TrackMap3DView(cache_dir=str(Path(self._dir.name) / "tiles"))
        self.view.resize(640, 480)
        self.view.show()
        pump(120)
        self.view._mode = MODE_GEODETIC
        self.view._opts["map3d_terrain"] = True
        self.cov = _dem.DemCoverage(z=12, x0=3000, y0=1500, cols=1, rows=1)
        self.view._dem_meta = self.cov
        self.view._dem_h = np.full((256, 256), 100.0, dtype=np.float32)
        self.view._dem_ref = 100.0
        self.view._origin = bbox_point(self.cov, 10, 10)

    def tearDown(self):
        try:
            self.view.close()
        except RuntimeError:
            pass
        self.view.deleteLater()
        pump(40)

    def test_terrain_on_and_home_zero(self):
        self.assertTrue(self.view._terrain_on())
        lat, lon = self.view._origin
        self.assertAlmostEqual(self.view._terrain_height(lat, lon), 0.0, places=3)

    def test_exaggeration_and_z_offset(self):
        self.view._dem_h[:, :] = 110.0
        self.view._opts["map3d_terrain_exag"] = 2.0
        self.view._opts["map3d_z_offset"] = 1.5
        lat, lon = self.view._origin
        self.assertAlmostEqual(self.view._terrain_height(lat, lon), 21.5, places=3)
        self.view._opts["map3d_terrain"] = False
        self.assertEqual(self.view._terrain_height(lat, lon), 0.0)

    def test_anchor_reference_follows_home(self):
        h = np.full((256, 256), 100.0, dtype=np.float32)
        h[:, 128:] = 200.0
        self.view._dem_h = h
        self.view._origin = bbox_point(self.cov, 10, 10)      # 左半 → 100
        self.view._opts["map3d_terrain_anchor"] = True
        self.view._refresh_dem_ref()
        self.assertAlmostEqual(self.view._dem_ref, 100.0, places=3)
        self.view._opts["map3d_terrain_anchor"] = False
        self.view._refresh_dem_ref()
        self.assertGreater(self.view._dem_ref, 100.0, "不锚定时应取整块中位数")

    def test_dem_status_text_has_fallback_message(self):
        self.assertIn("DEM", self.view._dem_status_text())
        self.view._opts["map3d_terrain"] = False
        self.assertIn("平面", self.view._dem_status_text())

    def test_radar_profile_roundtrip(self):
        tr = local_track()
        self.view.set_scene([{"key": "POS", "color": "#ff3b30", "tr": tr,
                              "primary": True}], "local")
        self.view.set_radar_profile(tr.t, tr.u - 2.0, "RFND.Dist")
        info = self.view.state()["radar"]
        self.assertEqual(info["points"], tr.t.size)
        self.assertEqual(info["label"], "RFND.Dist")
        self.assertTrue(info["enabled"])
        self.view.set_options({"map3d_rfnd_profile": False})
        self.assertFalse(self.view.state()["radar"]["enabled"])
        self.view.set_radar_profile([], [])
        self.assertEqual(self.view.state()["radar"]["points"], 0)


class _TempSettings(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory(prefix="apmlog_dem_settings_")
        self.addCleanup(self._dir.cleanup)
        self.path = Path(self._dir.name) / "settings.json"
        self._prev = st.Settings._instance
        st.Settings.set_instance(st.Settings(self.path))
        self.s = st.Settings.instance()

    def tearDown(self):
        st.Settings.set_instance(self._prev)


class TestPhase2Settings(_TempSettings):
    def test_controls_are_enabled_and_persist(self):
        dlg = st.SettingsDialog()
        try:
            for key in ("map3d_terrain", "map3d_terrain_anchor", "map3d_terrain_exag",
                        "map3d_z_offset", "map3d_dem_url", "map3d_rfnd_profile"):
                self.assertTrue(dlg._widgets[key].isEnabled(), key)
            dlg._widgets["map3d_terrain"].setChecked(True)
            dlg._widgets["map3d_terrain_anchor"].setChecked(False)
            dlg._widgets["map3d_terrain_exag"].setValue(2.5)
            dlg._widgets["map3d_z_offset"].setValue(-3.0)
            dlg._widgets["map3d_rfnd_profile"].setChecked(False)
            dlg._widgets["map3d_dem_url"].setText(
                "https://example.com/dem/{z}/{x}/{y}.png")
            dlg._widgets["map3d_dem_url"].editingFinished.emit()
            pump(30)
            self.assertTrue(self.s.get("map3d_terrain"))
            self.assertFalse(self.s.get("map3d_terrain_anchor"))
            self.assertAlmostEqual(self.s.get("map3d_terrain_exag"), 2.5)
            self.assertAlmostEqual(self.s.get("map3d_z_offset"), -3.0)
            self.assertFalse(self.s.get("map3d_rfnd_profile"))
            self.assertEqual(self.s.get("map3d_dem_url"),
                             "https://example.com/dem/{z}/{x}/{y}.png")
            self.assertLess(dlg.sizeHint().height(), 1040)
        finally:
            dlg.deleteLater()
            pump(30)

    def test_dem_url_clean_and_clamp(self):
        self.s.set("map3d_dem_url", "")
        self.assertEqual(self.s.get("map3d_dem_url"), st.DEFAULTS["map3d_dem_url"])
        self.s.set("map3d_z_offset", -999)
        self.assertEqual(self.s.get("map3d_z_offset"), -50.0)
        self.s.set("map3d_terrain_exag", 999)
        self.assertEqual(self.s.get("map3d_terrain_exag"), 5.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
