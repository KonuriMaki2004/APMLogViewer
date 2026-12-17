# -*- coding: utf-8 -*-
"""tests/test_gl_math_export.py —— 3D 数学辅助（FrameMatrices/姿态插值/抽稀/简化）与 KML/KMZ 导出测试。"""
from __future__ import annotations

import math
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import numpy as np

from apmlog.ui import _export3d as ex3
from apmlog.ui import _gl_math as gm


class TestGlMathExtensions(unittest.TestCase):
    def test_frame_matrices_projects_target_to_center(self) -> None:
        cam = gm.OrbitCamera(target=np.array([10.0, 20.0, 5.0]), distance=100.0, yaw=-35.0, pitch=30.0)
        fm = gm.FrameMatrices().update(cam, 800, 600, scene_radius=120.0)
        xy, _depth, w = gm.project(fm.mvp(), cam.target, 800, 600)
        self.assertGreater(float(w[0]), 0.0)
        self.assertAlmostEqual(float(xy[0]), 400.0, delta=1e-3)
        self.assertAlmostEqual(float(xy[1]), 300.0, delta=1e-3)

    def test_attitude_axes_convention(self) -> None:
        # Yaw=90° → 机头(+Y)转向东(+X)
        r90 = gm.rotation_enu(0.0, 0.0, 90.0)
        nose = r90 @ np.array([0.0, 1.0, 0.0])
        np.testing.assert_allclose(nose, [1.0, 0.0, 0.0], atol=1e-9)
        # Pitch=+10° → 机头抬向 +Z
        rp = gm.rotation_enu(0.0, 10.0, 0.0)
        nose_p = rp @ np.array([0.0, 1.0, 0.0])
        self.assertGreater(nose_p[2], 0.15)
        # Roll=+20° → 右翼(+X)下沉向 -Z
        rr = gm.rotation_enu(20.0, 0.0, 0.0)
        wing_r = rr @ np.array([1.0, 0.0, 0.0])
        self.assertLess(wing_r[2], -0.3)

    def test_lerp_angle_shortest_arc(self) -> None:
        self.assertAlmostEqual(gm.lerp_angle_deg(359.0, 1.0, 0.5), 0.0, places=6)
        self.assertAlmostEqual(gm.lerp_angle_deg(1.0, 359.0, 0.5), 0.0, places=6)
        self.assertAlmostEqual(gm.lerp_angle_deg(350.0, 10.0, 0.25), 355.0, places=6)

    def test_interp_attitude_smooth(self) -> None:
        t = np.array([0.0, 1.0, 2.0])
        r = np.array([0.0, 10.0, 20.0])
        p = np.array([-5.0, 5.0, 15.0])
        y = np.array([350.0, 10.0, 30.0])
        rr, pp, yy = gm.interp_attitude(0.5, t, r, p, y)
        self.assertAlmostEqual(rr, 5.0, places=6)
        self.assertAlmostEqual(pp, 0.0, places=6)
        self.assertAlmostEqual(yy, 0.0, places=6)

    def test_camera_view_heading_matches_projected_world_north(self) -> None:
        """指北针角度必须与真实正北 (0, 1, 0) 在屏幕上的投影方向一致，不能差 180°。"""
        # 四个基本朝向 + 斜向：验证屏幕投影正北方向与 (-sin(view_hdg), -cos(view_hdg)) 一致
        for yaw in (0.0, 90.0, 180.0, -180.0, -90.0, -35.0, -145.0, 42.0):
            cam = gm.OrbitCamera(target=np.zeros(3), distance=100.0, yaw=yaw, pitch=35.0)
            vh = gm.camera_view_heading(cam.yaw, cam.pitch)
            self.assertAlmostEqual(vh, cam.view_heading(), places=6)
            mvp = cam.mvp(800, 600)
            o_xy, _, _ = gm.project(mvp, np.array([0.0, 0.0, 0.0]), 800, 600)
            n_xy, _, _ = gm.project(mvp, np.array([0.0, 10.0, 0.0]), 800, 600)
            d_screen = n_xy - o_xy
            d_screen = d_screen / float(np.linalg.norm(d_screen))
            ang = math.radians(-vh)
            d_compass = np.array([math.sin(ang), -math.cos(ang)])
            # 透视俯角下水平投影有轻微纵横压缩，但象限与方向余弦必须高度同向（> 0.9）
            self.assertGreater(float(np.dot(d_screen, d_compass)), 0.9,
                               f"yaw={yaw}, view_hdg={vh}, screen={d_screen}, compass={d_compass}")

    def test_top_preset_stays_north_up_when_tilting_down(self) -> None:
        """俯视切出到 88° 时屏幕正北仍应朝上，不能瞬间 180° 翻转。"""
        cam = gm.OrbitCamera(target=np.zeros(3), distance=100.0)
        cam.preset("top")
        self.assertAlmostEqual(cam.view_heading(), 0.0, places=6)
        cam.orbit(0.0, -2.0)  # 从 89.4° 微微抬离俯视
        self.assertAlmostEqual(cam.view_heading(), 0.0, places=6)
        mvp = cam.mvp(800, 600)
        o_xy, _, _ = gm.project(mvp, np.array([0.0, 0.0, 0.0]), 800, 600)
        n_xy, _, _ = gm.project(mvp, np.array([0.0, 10.0, 0.0]), 800, 600)
        self.assertLess(float(n_xy[1] - o_xy[1]), -5.0, "俯视微调后正北应仍在屏幕上方")

    def test_chase_yaw_matches_view_heading(self) -> None:
        """机尾追踪相机 yaw=(hdg+180) 对应的 view_heading 应严格等于机身航向 hdg。"""
        for hdg in (0.0, 10.0, 90.0, 180.0, 270.0, 355.0):
            cam_yaw = (hdg + 180.0 + 180.0) % 360.0 - 180.0
            self.assertAlmostEqual(gm.camera_view_heading(cam_yaw, 18.0), hdg % 360.0, places=6)

    def test_world_per_pixel_and_model_scale_modes(self) -> None:
        wpp = gm.world_per_pixel(100.0, 45.0, 800)
        self.assertAlmostEqual(wpp, 200.0 * math.tan(math.radians(22.5)) / 800.0, places=6)
        s_real = gm.model_world_scale("real", 2.0, 100.0, 45.0, 800)
        s_px = gm.model_world_scale("fixed_px", 1.0, 200.0, 45.0, 800, pixel_radius=30.0)
        s_px2 = gm.model_world_scale("fixed_px", 1.0, 400.0, 45.0, 800, pixel_radius=30.0)
        self.assertAlmostEqual(s_real, 2.0, places=6)
        self.assertAlmostEqual(s_px2 / s_px, 2.0, places=5)

    def test_distance_decimate_indices(self) -> None:
        # 前 50 点悬停原地不动，后 100 点直线飞 100m
        e = np.concatenate([np.zeros(50), np.linspace(0.0, 100.0, 100)])
        n = np.zeros_like(e)
        u = np.full_like(e, 10.0)
        idx = gm.distance_decimate_indices(e, n, u, spacing_m=10.0)
        self.assertEqual(int(idx[0]), 0)
        self.assertEqual(int(idx[-1]), e.size - 1)
        # 悬停段只留起点，不堆密密麻麻垂线
        self.assertLessEqual(int(np.sum(idx < 50)), 2)
        self.assertGreaterEqual(idx.size, 10)
        self.assertLessEqual(idx.size, 14)

    def test_douglas_peucker_preserves_turns_and_forced_points(self) -> None:
        # L 型折线：0..50 直线向东，50..100 直线向北
        a = np.stack([np.linspace(0, 50, 51), np.zeros(51), np.zeros(51)], axis=1)
        b = np.stack([np.full(50, 50.0), np.linspace(1, 50, 50), np.zeros(50)], axis=1)
        pts = np.concatenate([a, b], axis=0)
        kept = gm.douglas_peucker_3d(pts, tol_m=0.5, keep_indices=[25])
        self.assertIn(0, kept)
        self.assertIn(25, kept)
        self.assertIn(50, kept)
        self.assertIn(100, kept)
        self.assertLess(kept.size, 10)


class TestExport3D(unittest.TestCase):
    def test_kml_and_kmz_export(self) -> None:
        tracks = [{
            "key": "POS",
            "label": "EKF 融合位置",
            "color": "#ff3b30",
            "lat": [38.961, 38.962, 38.963],
            "lon": [117.320, 117.321, 117.322],
            "alt": [10.0, 35.0, 20.0],
            "primary": True,
        }]
        wps = [{"seq": 1, "lat": 38.9615, "lon": 117.3205, "alt": 30.0},
               {"seq": 2, "lat": 38.9625, "lon": 117.3215, "alt": 30.0}]
        evs = [{"t": 12.5, "kind": "ERR", "severity": "error", "text": "EKF 警告",
                "lat": 38.962, "lon": 117.321, "alt": 35.0}]
        xml_txt = ex3.build_kml(tracks, waypoints=wps, events=evs)
        root = ET.fromstring(xml_txt)
        self.assertTrue(root.tag.endswith("kml"))
        self.assertIn("EKF 融合位置", xml_txt)
        self.assertIn("WP#1", xml_txt)
        self.assertIn("EKF 警告", xml_txt)
        self.assertEqual(ex3.kml_color("#ff3b30", 1.0), "ff303bff")

        with tempfile.TemporaryDirectory() as td:
            kml_p = ex3.export_kml(Path(td) / "out.kml", tracks, waypoints=wps, events=evs)
            kmz_p = ex3.export_kmz(Path(td) / "out.kmz", tracks, waypoints=wps, events=evs)
            self.assertTrue(kml_p.is_file() and kml_p.stat().st_size > 200)
            self.assertTrue(kmz_p.is_file())
            with zipfile.ZipFile(kmz_p, "r") as zf:
                self.assertIn("doc.kml", zf.namelist())
                self.assertIn("WP#2", zf.read("doc.kml").decode("utf-8"))
