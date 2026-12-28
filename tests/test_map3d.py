# -*- coding: utf-8 -*-
"""tests/test_map3d.py —— 3D 地图纯数学、机型识别、降级与设置接线。

offscreen 下 ``QOpenGLWidget`` 没有上下文（实测 ``isValid() == False``），
所以本文件重点验证：

* 几何/相机/投影/姿态语义（纯 numpy，必须正确）；
* 8 个内置机型网格都能生成且有限；
* ``TrackMap3DView`` 在无 GL 环境**不崩**、发 ``failed``、数据接口可调用；
* ``TrackMapWidget`` 切换到 3D 失败后**自动回 2D**，旧 API 与信号不变；
* ``map3d_*`` 设置落盘、夹取、非法值回退。

渲染结果本身需要真有 OpenGL 的桌面环境人工复核（见 docs/3D_MAP_PLAN.md）。
"""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np                                       # noqa: E402
from PySide6 import QtCore, QtWidgets                    # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apmlog.core.model import TrackResult                 # noqa: E402
from apmlog.ui import _gl_math as gm                     # noqa: E402
from apmlog.ui import model3d as m3                      # noqa: E402
from apmlog.ui import settings as st                     # noqa: E402
from apmlog.ui.trackmap import TrackMapWidget            # noqa: E402
from apmlog.ui.trackmap3d import (TrackMap3DView, clip_alpha,
                                  penetration_mask)          # noqa: E402

APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])


def pump(ms: int = 200) -> None:
    end = QtCore.QElapsedTimer()
    end.start()
    while end.elapsed() < ms:
        APP.processEvents()
        QtCore.QThread.msleep(10)


def make_local(n: int = 120) -> TrackResult:
    t = np.linspace(0.0, 60.0, n)
    e = np.linspace(0.0, 120.0, n) + 8.0 * np.sin(t / 7.0)
    north = np.linspace(0.0, 60.0, n)
    u = np.clip(np.linspace(0.0, 25.0, n) - 6.0 * np.sin(t / 15.0), 0.0, 30.0)
    return TrackResult(kind="local", t=t, alt=u, e=e, n=north, u=u,
                       speed=np.full(n, 4.0), src_names=["VISP"])


class _TempSettings(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory(prefix="apmlog_3d_")
        self.addCleanup(self._dir.cleanup)
        self.path = Path(self._dir.name) / "settings.json"
        self._prev = st.Settings._instance
        st.Settings.set_instance(st.Settings(self.path))
        self.s = st.Settings.instance()

    def tearDown(self):
        st.Settings.set_instance(self._prev)


# --------------------------------------------------------------------------- #
# 纯数学
# --------------------------------------------------------------------------- #


class TestGlMath(unittest.TestCase):
    def test_camera_target_projects_to_screen_center(self):
        cam = gm.OrbitCamera(target=np.array([10.0, 20.0, 5.0]), distance=80.0,
                             yaw=-30.0, pitch=25.0)
        p, depth, w = gm.project(cam.mvp(800, 600), cam.target, 800, 600)
        self.assertAlmostEqual(float(p[0]), 400.0, delta=0.5)
        self.assertAlmostEqual(float(p[1]), 300.0, delta=0.5)
        self.assertGreater(float(w[0]), 0.0)
        self.assertTrue(-1.0 <= float(depth[0]) <= 1.0)

    def test_camera_distance_and_presets(self):
        cam = gm.OrbitCamera(target=np.zeros(3), distance=100.0, yaw=-35.0, pitch=30.0)
        eye = cam.eye()
        self.assertAlmostEqual(float(np.linalg.norm(eye - cam.target)), 100.0, places=6)
        self.assertGreater(float(eye[2]), 0.0, "pitch>0 时相机应在目标上方")
        cam.preset("top")
        self.assertGreater(cam.pitch, 89.0)
        self.assertTrue(np.allclose(cam.up(), [0.0, 1.0, 0.0]), "俯视应以北为 up")
        cam.preset("east")
        self.assertAlmostEqual(cam.yaw, 90.0)
        self.assertAlmostEqual(cam.pitch, 0.0)

    def test_rotation_semantics(self):
        """yaw 顺时针；pitch 抬头；roll 右翼下沉。"""
        nose = np.array([0.0, 1.0, 0.0])
        right = np.array([1.0, 0.0, 0.0])
        v = gm.rotation_enu(0, 0, 90) @ nose
        self.assertAlmostEqual(float(v[0]), 1.0, places=6)   # 机头指东
        self.assertAlmostEqual(float(v[1]), 0.0, places=6)
        v = gm.rotation_enu(0, 10, 0) @ nose
        self.assertGreater(float(v[2]), 0.0, "抬头应让机头 z 变大")
        v = gm.rotation_enu(10, 0, 0) @ right
        self.assertLess(float(v[2]), 0.0, "右滚应让右翼下沉")

    def test_projection_behind_camera_has_negative_w(self):
        cam = gm.OrbitCamera(target=np.zeros(3), distance=50.0, yaw=0.0, pitch=0.0)
        mvp = cam.mvp(640, 480)
        _p, _d, w = gm.project(mvp, np.array([[0.0, 1000.0, 0.0]]), 640, 480)
        self.assertLess(float(w[0]), 0.0)

    def test_pan_and_zoom_are_bounded(self):
        cam = gm.OrbitCamera(target=np.zeros(3), distance=100.0)
        cam.zoom(100)
        self.assertGreaterEqual(cam.distance, cam.min_distance)
        cam.zoom(-100)
        self.assertLessEqual(cam.distance, cam.max_distance)
        cam.orbit(1000, 1000)
        self.assertLessEqual(cam.pitch, cam.MAX_PITCH)
        self.assertGreaterEqual(cam.pitch, cam.MIN_PITCH)


# --------------------------------------------------------------------------- #
# 机型
# --------------------------------------------------------------------------- #


class TestModelDetection(unittest.TestCase):
    def _guess(self, **kv):
        return m3.detect_model({k: (float(v), None) for k, v in kv.items()})

    def test_quad_x_h_plus(self):
        self.assertEqual(self._guess(FRAME_CLASS=1, FRAME_TYPE=1).model_id, "quad_x")
        self.assertEqual(self._guess(FRAME_CLASS=1, FRAME_TYPE=3).model_id, "quad_h")
        self.assertEqual(self._guess(FRAME_CLASS=1, FRAME_TYPE=0).model_id, "quad_plus")

    def test_hexa_octa_vtol_plane(self):
        self.assertEqual(self._guess(FRAME_CLASS=2).model_id, "hexa_x")
        self.assertEqual(self._guess(FRAME_CLASS=3).model_id, "octa_x")
        g = self._guess(Q_ENABLE=1, Q_FRAME_CLASS=1, Q_FRAME_TYPE=1)
        self.assertEqual(g.model_id, "vtol")
        self.assertIn("Q_ENABLE", g.basis)
        self.assertEqual(m3.detect_model({"TECS_PITCH_MAX": (5.0, None)}).model_id, "plane")

    def test_empty_and_unknown_fall_back_to_arrow(self):
        g = m3.detect_model({})
        self.assertEqual(g.model_id, "arrow")
        self.assertTrue(g.basis)
        self.assertEqual(self._guess(FRAME_CLASS=6).model_id, "arrow", "直升机没有内置模型")
        self.assertEqual(m3.detect_model(None).model_id, "arrow")

    def test_basis_mentions_parameters(self):
        g = self._guess(FRAME_CLASS=1, FRAME_TYPE=3)
        self.assertIn("FRAME_CLASS", g.basis)
        self.assertIn("FRAME_TYPE", g.basis)
        self.assertEqual(g.evidence["FRAME_CLASS"], 1.0)

    def test_all_models_build_finite_geometry(self):
        for mid in m3.MODEL_ORDER:
            mesh = m3.build_mesh(mid)
            self.assertFalse(mesh.is_empty(), mid)
            lo, hi = mesh.bounds()
            self.assertTrue(np.isfinite(lo).all() and np.isfinite(hi).all(), mid)
            self.assertGreater(float(np.linalg.norm(hi - lo)), 0.5, mid)
        self.assertIs(m3.build_mesh("quad_x"), m3.build_mesh("quad_x"), "网格应缓存")
        self.assertFalse(m3.build_mesh("不存在").is_empty(), "未知机型退 arrow")


# --------------------------------------------------------------------------- #
# 3D 视图降级与数据接口
# --------------------------------------------------------------------------- #


class TestTrackMap3DViewDegraded(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory(prefix="apmlog_3dview_")
        self.addCleanup(self._dir.cleanup)
        self.view = TrackMap3DView(cache_dir=str(Path(self._dir.name) / "tiles"))
        self.view.resize(800, 600)
        self.failed: list[str] = []
        self.view.failed.connect(self.failed.append)
        self.view.show()
        pump(200)

    def tearDown(self):
        try:
            self.view.close()
        except RuntimeError:
            pass
        self.view.deleteLater()
        pump(60)

    def test_offscreen_reports_unavailable_without_crashing(self):
        self.assertFalse(self.view.isValid())
        self.assertFalse(self.view.gl_available())
        self.assertTrue(self.failed, "必须发 failed 信号，供外层回退")
        self.assertIn("OpenGL", self.failed[0])
        self.assertTrue(self.view.failure_reason())

    def test_data_api_works_without_gl(self):
        self.view.set_params({"FRAME_CLASS": (2.0, None)})
        self.assertEqual(self.view.model_info()["id"], "hexa_x")
        self.view.set_scene([{"key": "POS", "label": "POS", "color": "#ff3b30",
                              "tr": make_local(), "primary": True}], "local")
        self.view.set_events([{"t": 30.0, "severity": "critical"}])
        self.view.set_attitude([0.0, 30.0], [5.0, 6.0], [1.0, 2.0], [90.0, 95.0])
        self.view.set_altitude([0.0, 30.0], [0.0, 20.0])
        self.view.set_time(30.0)
        self.view.set_playhead(30.0)
        self.view.set_track_follow(True)
        stt = self.view.state()
        self.assertEqual(stt["mode"], "local")
        self.assertEqual(stt["tracks"], 1)
        self.assertEqual(stt["points"], make_local().n_points)
        self.assertAlmostEqual(stt["time"], 30.0)
        self.assertFalse(stt["available"])
        self.assertTrue(self.view.export_png(str(Path(self._dir.name) / "3d.png")))

    def test_events_get_enu_positions(self):
        self.view.set_scene([{"key": "POS", "color": "#00e5ff", "tr": make_local(),
                              "primary": True}], "local")
        self.view.set_events([{"t": 30.0, "severity": "warn"},
                              {"t": float("nan"), "severity": "warn"},
                              {"severity": "info"}])
        self.assertEqual(self.view._event_pos.shape, (1, 3), "坏时间点必须被丢弃")
        self.assertTrue(np.isfinite(self.view._event_pos).all())
        self.view.set_events([{"t": 30.0}])
        # 30s 时轨迹应在约 (60, 30) 的位置上
        self.assertAlmostEqual(float(self.view._event_pos[0, 0]), 60.0, delta=8.0)
        self.assertAlmostEqual(float(self.view._event_pos[0, 1]), 30.0, delta=8.0)

    def test_follow_camera_tracks_cursor(self):
        self.view.set_scene([{"key": "POS", "color": "#00e5ff", "tr": make_local(),
                              "primary": True}], "local")
        self.view.set_options({"map3d_camera": "follow"})
        self.view.set_time(10.0)
        t1 = self.view._cam.target.copy()
        self.view.set_time(50.0)
        t2 = self.view._cam.target.copy()
        self.assertGreater(float(np.linalg.norm(t2 - t1)), 1.0, "跟随模式下注视点要动")

    def test_options_are_coerced(self):
        self.view.set_options({"map3d_color": "bogus", "map3d_camera": "bogus",
                               "map3d_model_scale": "x", "map3d_model": "不存在"})
        opts = self.view.options()
        self.assertEqual(opts["map3d_color"], "track")
        self.assertEqual(opts["map3d_camera"], "orbit")
        self.assertEqual(opts["map3d_model"], "auto")
        self.assertAlmostEqual(float(opts["map3d_model_scale"]), 1.0)


# --------------------------------------------------------------------------- #
# TrackMapWidget 切换 / 兼容
# --------------------------------------------------------------------------- #


class TestTrackMapSwitching(_TempSettings):
    def setUp(self):
        super().setUp()
        self._cache = tempfile.TemporaryDirectory(prefix="apmlog_tc_")
        self.addCleanup(self._cache.cleanup)
        self.w = TrackMapWidget(cache_dir=str(Path(self._cache.name) / "tiles"))
        self.w.resize(900, 640)
        self.w.show()
        pump(120)
        self.w._tiles.set_online(False)          # 单测不发网络请求

    def tearDown(self):
        try:
            self.w.close()
        except RuntimeError:
            pass
        pump(60)
        super().tearDown()

    def test_default_is_2d_and_view_is_still_qgraphicsview(self):
        self.assertEqual(self.w.view_mode(), "2d")
        self.assertIsInstance(self.w.view, QtWidgets.QGraphicsView)
        self.assertEqual(self.w.state()["view_mode"], "2d")
        self.assertTrue(self.w.state()["view3d"]["available"] is False)

    def test_switch_to_3d_falls_back_to_2d(self):
        self.w.set_tracks([make_local()])
        self.w.set_params({"FRAME_CLASS": (1.0, None), "FRAME_TYPE": (1.0, None)})
        self.w.set_view_mode("3d")
        pump(350)
        self.assertEqual(self.w.view_mode(), "2d", "无 GL 环境必须自动回退")
        self.assertEqual(self.w._stack.currentIndex(), 0)
        self.assertTrue(self.w._view3d_error)
        self.assertIn("回退", self.w._view_hint.text())
        self.assertEqual(self.w.state()["view_mode"], "2d")

    def test_switch_back_and_forth_is_idempotent(self):
        self.w.set_tracks([make_local()])
        self.w.set_view_mode("3d")
        pump(250)
        self.w.set_view_mode("2d")
        self.w.set_view_mode("2d")
        self.assertEqual(self.w.view_mode(), "2d")
        self.assertEqual(self.w._stack.currentIndex(), 0)

    def test_legacy_api_and_signals_unchanged(self):
        tr = make_local()
        seen: list[float] = []
        self.w.timeChanged.connect(seen.append)
        self.w.set_tracks([tr])
        self.w.set_track(tr)
        self.w.set_events([{"t": 10.0, "severity": "warn"}])
        self.w.set_regions([{"t0": 1.0, "t1": 2.0, "severity": "warn"}])
        self.w.set_attitude([0.0], [0.0], [0.0], [0.0])
        self.w.set_altitude([0.0], [1.0], "气压")
        self.w.set_battery([0.0], [16.0], [2.0])
        self.w.set_track_follow(True)
        self.w.set_playhead(20.0)
        self.w.set_time(20.0)
        self.assertEqual(seen, [], "set_time 不得回发 timeChanged")
        self.w.set_playback_follow(True)
        self.assertTrue(self.w.track_follow())
        self.assertTrue(self.w.export_png(str(Path(self._cache.name) / "2d.png")))
        self.assertGreater(self.w.zoom(), 0.0)
        self.assertIn("mode", self.w.state())

    def test_visibility_is_forwarded_without_3d(self):
        a = make_local()
        b = make_local()
        b.key, b.label = "GPS", "GPS"
        self.w.set_tracks([a, b])
        self.w.legend.set_visible(["GPS"])
        self.w._on_legend(["GPS"])
        self.assertEqual(self.w.visible_tracks(), ["GPS"])
        self.assertEqual(self.w.view_mode(), "2d")

    def test_default_view_setting_can_request_3d(self):
        self.s.set("map3d_default_view", "3d")
        self.s.set("map3d_last_view", "3d")
        self.w.set_tracks([make_local()])
        got = self.w.apply_default_view()
        pump(300)
        self.assertEqual(got, "3d")            # 请求值（随后会因无 GL 降级）
        self.assertEqual(self.w.view_mode(), "2d")
        self.assertTrue(self.w._view3d_error)

    def test_model_info_uses_params_even_in_2d(self):
        self.w.set_params({"FRAME_CLASS": (3.0, None)})
        info = self.w.model_info()
        self.assertEqual(info["id"], "octa_x")
        self.assertTrue(info["auto"])
        self.assertIn("FRAME_CLASS", info["basis"])


# --------------------------------------------------------------------------- #
# 设置
# --------------------------------------------------------------------------- #


class TestMap3DSettings(_TempSettings):
    def test_defaults_and_clean(self):
        self.assertEqual(self.s.get("map3d_default_view"), "2d")
        self.assertEqual(self.s.get("map3d_model"), "auto")
        self.assertTrue(self.s.get("map3d_drop_lines"))
        self.s.set("map3d_model", "quad_h")
        self.assertEqual(self.s.get("map3d_model"), "quad_h")
        self.s.set("map3d_model", "不存在")
        self.assertEqual(self.s.get("map3d_model"), "auto", "非法机型回默认")
        self.s.set("map3d_color", "nope")
        self.assertEqual(self.s.get("map3d_color"), "track")
        self.s.set("map3d_camera", "nope")
        self.assertEqual(self.s.get("map3d_camera"), "orbit")
        self.s.set("map3d_default_view", "nope")
        self.assertEqual(self.s.get("map3d_default_view"), "2d")

    def test_ranges_are_clamped(self):
        self.s.set("map3d_model_scale", 99.0)
        self.assertEqual(self.s.get("map3d_model_scale"), 5.0)
        self.s.set("map3d_model_scale", -1.0)
        self.assertEqual(self.s.get("map3d_model_scale"), 0.2)
        self.s.set("map3d_z_offset", -999)
        self.assertEqual(self.s.get("map3d_z_offset"), -50.0)
        self.s.set("map3d_terrain_exag", 999)
        self.assertEqual(self.s.get("map3d_terrain_exag"), 5.0)

    def test_roundtrip_and_retired_key_untouched(self):
        self.s.set("map3d_model", "vtol")
        self.s.set("map3d_dem_url", "https://example.com/{z}/{x}/{y}.png")
        self.assertTrue(self.path.exists())
        again = st.Settings(self.path)
        self.assertEqual(again.get("map3d_model"), "vtol")
        self.assertEqual(again.get("map3d_dem_url"), "https://example.com/{z}/{x}/{y}.png")
        self.assertNotIn("gauge_3d", st.DEFAULTS)
        self.assertIn("gauge_3d", st.RETIRED_KEYS)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertNotIn("gauge_3d", raw)

    def test_dialog_has_group_and_widgets(self):
        dlg = st.SettingsDialog()
        try:
            dlg.ensurePolished()
            dlg.layout().activate()
            for key in ("map3d_default_view", "map3d_model", "map3d_model_scale",
                        "map3d_color", "map3d_camera", "map3d_drop_lines",
                        "map3d_body_axes", "map3d_speed_vector", "map3d_terrain",
                        "map3d_terrain_anchor", "map3d_terrain_exag",
                        "map3d_z_offset", "map3d_dem_url", "map3d_rfnd_profile"):
                self.assertIn(key, dlg._widgets, key)
            # 阶段 2 已落地：这些项必须可操作（不再是“置灰占位”）
            self.assertTrue(dlg._widgets["map3d_terrain"].isEnabled())
            self.assertTrue(dlg._widgets["map3d_terrain_anchor"].isEnabled())
            self.assertTrue(dlg._widgets["map3d_z_offset"].isEnabled())
            self.assertTrue(dlg._widgets["map3d_dem_url"].isEnabled())
            self.assertTrue(dlg._widgets["map3d_rfnd_profile"].isEnabled())
            self.assertLess(dlg.sizeHint().height(), 1040,
                            "设置页仍要能整页放进 1080 屏（不靠滚动条）")
        finally:
            dlg.deleteLater()
            pump(40)

    def test_dialog_edits_are_persisted(self):
        dlg = st.SettingsDialog()
        try:
            dlg._widgets["map3d_model"].setCurrentIndex(
                max(0, dlg._widgets["map3d_model"].findData("octa_x")))
            dlg._widgets["map3d_drop_lines"].setChecked(False)
            pump(30)
            self.assertEqual(self.s.get("map3d_model"), "octa_x")
            self.assertFalse(self.s.get("map3d_drop_lines"))
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.assertEqual(raw["map3d_model"], "octa_x")
        finally:
            dlg.deleteLater()
            pump(40)


class TestAdvanced3D(unittest.TestCase):
    """P0/P1/P2 新增逻辑：时间裁剪、穿地、着色、航点与设置解禁。"""

    def test_clip_alpha_semantics(self):
        self.assertEqual(clip_alpha(10, 5, 1), 0.0, "仅已飞过：未来点透明")
        self.assertEqual(clip_alpha(4, 5, 1), 1.0)
        self.assertEqual(clip_alpha(0, 10, 2, trail_sec=15), 1.0, "彗尾内全亮")
        self.assertEqual(clip_alpha(0, 20, 2, trail_sec=5, past_alpha=0.25), 0.25)
        self.assertEqual(clip_alpha(0, 5, 0, sel=(10.0, 20.0)), 0.28)

    def test_penetration_mask_threshold(self):
        m = penetration_mask([10.0, 10.0, 10.0], [10.0, 11.0, 12.1], 2.0)
        self.assertFalse(bool(m[0]))
        self.assertFalse(bool(m[1]))
        self.assertTrue(bool(m[2]))

    def _view(self):
        tmp = tempfile.TemporaryDirectory(prefix="apmlog_adv3d_")
        self.addCleanup(tmp.cleanup)
        view = TrackMap3DView(cache_dir=str(Path(tmp.name) / "tiles"))
        view.resize(800, 600)
        view.show()
        pump(120)
        self.addCleanup(lambda: (view.close(), view.deleteLater()))
        return view

    def test_aux_color_modes_and_waypoints(self):
        view = self._view()
        tr = make_local()
        n = tr.t.size
        tr.lat = np.full(n, 38.961)
        tr.lon = np.full(n, 117.310)
        view.set_scene([{"key": "POS", "label": "POS", "color": "#ff3b30",
                         "tr": tr, "primary": True}], "geodetic")
        view.set_aux_series(vibe_t=[0.0, 60.0], vibe_v=[2.0, 8.0],
                            volt_t=[0.0, 60.0], volt_v=[16.8, 14.0],
                            modes_t=[0.0, 30.0], mode_names=["STABILIZE", "LOITER"])
        item = view._tracks[0]
        self.assertEqual(item.vibe.size, n)
        self.assertGreater(float(item.vibe[-1]), float(item.vibe[0]))
        self.assertEqual(item.mode_name[0], "STABILIZE")
        self.assertEqual(item.mode_name[-1], "LOITER")
        for mode in ("vibe", "batt", "climb", "track"):
            cols = view._track_colors(item, mode, 0.0, 10.0)
            self.assertEqual(cols.shape, (n, 4), mode)
        mode_cols = view._track_colors(item, "mode", 0.0, 1.0)
        self.assertEqual(mode_cols.shape, (n, 4))
        self.assertFalse(np.allclose(mode_cols[0], mode_cols[-1]),
                         "飞行模式着色应随模式变化")
        view.set_waypoints([{"lat": 38.961, "lon": 117.310, "alt": 10.0},
                            {"lat": 38.962, "lon": 117.311, "alt": 12.0}])
        self.assertEqual(view.state()["waypoints"], 2)

    def test_ground_z_series_uses_dem(self):
        from apmlog.ui import _dem
        from apmlog.ui import _tilemath as tm
        view = self._view()
        lat, lon = 38.961, 117.310
        cov = _dem.DemCoverage(z=12, x0=3000, y0=1500, cols=1, rows=1)
        view._mode = "geodetic"
        view._opts["map3d_terrain"] = True
        view._dem_meta = cov
        view._dem_h = np.full((256, 256), 100.0, dtype=np.float32)
        view._dem_ref = 100.0
        view._origin = (lat, lon)
        tr = make_local()
        tr.lat = np.full(tr.t.size, lat)
        tr.lon = np.full(tr.t.size, lon)
        view.set_scene([{"key": "POS", "color": "#ff3b30", "tr": tr,
                         "primary": True}], "geodetic")
        zg = view._ground_z_series(view._tracks[0], tr.t.size)
        self.assertTrue(np.allclose(zg, 0.0, atol=1e-6), "Home 贴地锚定后地面为 0")

    def test_playhead_does_not_rebuild_track_vbo(self):
        view = self._view()
        called: list[int] = []
        view._follow_time = True
        view._rebuild_static = lambda: called.append(1)   # type: ignore[method-assign]
        view.set_playhead(12.0)
        self.assertEqual(called, [], "播放推进不得重建轨迹/地面批次")
        self.assertAlmostEqual(float(view._playhead), 12.0)

    def test_new_options_reach_view(self):
        view = self._view()
        view.set_options({"map3d_model_size_mode": "real",
                          "map3d_drop_spacing_m": 12.5,
                          "map3d_curtain": True,
                          "map3d_trail_mode": True,
                          "map3d_trail_sec": 22.0,
                          "map3d_show_waypoints": False})
        opts = view.options()
        self.assertEqual(opts["map3d_model_size_mode"], "real")
        self.assertAlmostEqual(opts["map3d_drop_spacing_m"], 12.5)
        self.assertTrue(opts["map3d_curtain"])
        self.assertTrue(opts["map3d_trail_mode"])
        self.assertAlmostEqual(opts["map3d_trail_sec"], 22.0)
        self.assertFalse(opts["map3d_show_waypoints"])

    def test_trackmap_new_feeders_do_not_crash(self):
        w = TrackMapWidget(cache_dir=str(Path(tempfile.mkdtemp()) / "tc"))
        w.resize(600, 400)
        w.show()
        pump(80)
        try:
            w.set_modes([(0.0, 10.0, "LOITER")])
            w.set_aux_series(vibe_t=[0.0], vibe_v=[1.0], volt_t=[0.0], volt_v=[16.0])
            w.set_waypoints([{"lat": 38.96, "lon": 117.31, "alt": 5.0}])
            w.set_selection(1.0, 2.0)
            self.assertEqual(w.view_mode(), "2d")
        finally:
            w.close()
            pump(40)

    def test_panoramic_two_layer_ground_coverage(self):
        """短距离航线应同时生成近景高清与远景全景双层地形，不再只剩小方块。"""
        v = TrackMap3DView(cache_dir=str(Path(tempfile.mkdtemp()) / "pc"))
        try:
            t = np.linspace(0.0, 20.0, 40)
            lat = np.full_like(t, 38.96175) + np.linspace(0.0, 0.0008, 40)
            lon = np.full_like(t, 117.32044) + np.linspace(0.0, 0.0008, 40)
            tr = TrackResult(kind="geodetic", t=t, lat=lat, lon=lon,
                             alt=np.full_like(t, 20.0),
                             e=np.linspace(0.0, 70.0, 40),
                             n=np.linspace(0.0, 90.0, 40),
                             u=np.full_like(t, 20.0),
                             speed=np.full_like(t, 4.0), src_names=["POS"])
            v.set_scene([{"key": "POS", "label": "POS", "color": "#ff3b30",
                          "tr": tr, "primary": True, "visible": True}], "geodetic")
            v._prepare_ground()
            self.assertIsNotNone(v._ground_meta)
            self.assertIsNotNone(v._ground_far_meta)
            self.assertLess(v._ground_far_meta.z, v._ground_meta.z,
                            "远景全景层应使用更广视野的缩放级")
            self.assertLessEqual(v._ground_meta.cols * v._ground_meta.rows, v.MAX_GROUND_TILES)
            self.assertLessEqual(v._ground_far_meta.cols * v._ground_far_meta.rows,
                                 v.MAX_FAR_GROUND_TILES)
            self.assertIsNotNone(v._ground_image)
            self.assertIsNotNone(v._ground_far_image)
            # 近景画布未加载像素应为全透明，以便透出远景
            self.assertEqual(v._ground_image.pixelColor(0, 0).alpha(), 0)
        finally:
            v.close()
            pump(30)


class TestNewSettingsKeys(_TempSettings):
    def test_new_keys_and_no_scroll(self):
        dlg = st.SettingsDialog()
        try:
            for key in ("map3d_model_size_mode", "map3d_drop_spacing_m",
                        "map3d_curtain", "map3d_trail_mode", "map3d_trail_sec",
                        "map3d_show_waypoints"):
                self.assertIn(key, dlg._widgets, key)
            self.assertEqual(dlg._tabs.count(), 2)
            self.assertFalse(dlg.findChildren(QtWidgets.QScrollArea),
                             "设置页严禁引入 QScrollArea")
            self.assertLess(dlg.sizeHint().height(), 1080)
        finally:
            dlg.deleteLater()
            pump(30)

    def test_new_keys_persist_and_clamp(self):
        self.s.set("map3d_model_size_mode", "real")
        self.s.set("map3d_drop_spacing_m", 12.5)
        self.s.set("map3d_curtain", True)
        self.s.set("map3d_trail_mode", True)
        self.s.set("map3d_trail_sec", 30.0)
        self.s.set("map3d_show_waypoints", False)
        self.assertEqual(self.s.get("map3d_model_size_mode"), "real")
        self.assertAlmostEqual(self.s.get("map3d_drop_spacing_m"), 12.5)
        self.assertTrue(self.s.get("map3d_curtain"))
        self.assertAlmostEqual(self.s.get("map3d_trail_sec"), 30.0)
        self.s.set("map3d_drop_spacing_m", 999)
        self.assertEqual(self.s.get("map3d_drop_spacing_m"), 50.0)
        self.s.set("map3d_model_size_mode", "bad")
        self.assertEqual(self.s.get("map3d_model_size_mode"), "fixed_px")


if __name__ == "__main__":
    unittest.main(verbosity=2)