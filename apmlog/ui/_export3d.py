# -*- coding: utf-8 -*-
"""_export3d —— 3D 轨迹导出为 KML / KMZ（零第三方依赖，纯标准库）。

生成的 KML/KMZ 可直接用 Google Earth Pro 或奥维互动地图打开，包含：
* 多条 3D 轨迹（支持 ``relativeToGround`` 或 ``absolute``，带半透明高度幕墙）；
* 规划航线（CMD 航点）与编号标牌；
* Home / 起飞 / 降落 / 告警事件点标记。
"""
from __future__ import annotations

import math
import zipfile
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence
import xml.etree.ElementTree as ET

import numpy as np

__all__ = ["build_kml", "export_kml", "export_kmz", "kml_color"]

_KML_NS = "http://www.opengis.net/kml/2.2"


def kml_color(hex_rgb: str, alpha: float = 1.0) -> str:
    """``#rrggbb`` + alpha(0..1) → KML 颜色 ``aabbggrr``（注意 KML 是 BGR 顺序）。"""
    s = str(hex_rgb or "#00e5ff").strip().lstrip("#")
    if len(s) != 6:
        s = "00e5ff"
    try:
        r = int(s[0:2], 16)
        g = int(s[2:4], 16)
        b = int(s[4:6], 16)
    except ValueError:
        r, g, b = 0, 229, 255
    a = max(0, min(255, int(round(max(0.0, min(1.0, float(alpha))) * 255.0))))
    return f"{a:02x}{b:02x}{g:02x}{r:02x}"


def _valid_lla(lat: float, lon: float, alt: float) -> bool:
    return (math.isfinite(lat) and math.isfinite(lon) and math.isfinite(alt)
            and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0
            and not (abs(lat) < 1e-7 and abs(lon) < 1e-7))


def _add_style(doc: ET.Element, sid: str, line_color: str, width: float = 3.0,
               poly_color: Optional[str] = None) -> None:
    st = ET.SubElement(doc, "Style", id=sid)
    ls = ET.SubElement(st, "LineStyle")
    ET.SubElement(ls, "color").text = line_color
    ET.SubElement(ls, "width").text = f"{float(width):.1f}"
    if poly_color:
        ps = ET.SubElement(st, "PolyStyle")
        ET.SubElement(ps, "color").text = poly_color


def build_kml(tracks: Sequence[dict[str, Any]], *,
              name: str = "APMLogViewer 3D 航迹",
              waypoints: Optional[Sequence[dict[str, Any]]] = None,
              events: Optional[Sequence[dict[str, Any]]] = None,
              altitude_mode: str = "relativeToGround",
              extrude: bool = True,
              max_points: int = 8000) -> str:
    """构建标准 KML 2.2 XML 字符串。

    ``tracks`` 每项为 dict：``{"key", "label", "color", "lat", "lon", "alt"}``
    （或直接传含 ``tr`` 的 ``_track_specs`` 格式）。
    """
    alt_mode = altitude_mode if altitude_mode in ("relativeToGround", "absolute", "clampToGround") else "relativeToGround"
    kml = ET.Element("kml", xmlns=_KML_NS)
    doc = ET.SubElement(kml, "Document")
    ET.SubElement(doc, "name").text = str(name or "APMLogViewer 3D 航迹")

    _add_style(doc, "wp_line", kml_color("#ffd166", 0.90), width=2.2)
    _add_style(doc, "event_pin", kml_color("#ff6b6b", 0.95), width=2.0)

    folder_tr = ET.SubElement(doc, "Folder")
    ET.SubElement(folder_tr, "name").text = "飞行轨迹"

    for idx, item in enumerate(tracks or ()):
        tr = item.get("tr") if isinstance(item, dict) else None
        if tr is not None:
            lat = np.asarray(getattr(tr, "lat", ()), dtype=np.float64)
            lon = np.asarray(getattr(tr, "lon", ()), dtype=np.float64)
            alt = np.asarray(getattr(tr, "alt", ()), dtype=np.float64)
            if alt.size != lat.size or not bool(np.isfinite(alt).any()):
                alt = np.asarray(getattr(tr, "u", ()), dtype=np.float64)
        else:
            lat = np.asarray(item.get("lat", ()), dtype=np.float64)
            lon = np.asarray(item.get("lon", ()), dtype=np.float64)
            alt = np.asarray(item.get("alt", ()), dtype=np.float64)
        n = int(min(lat.size, lon.size, alt.size))
        if n < 2:
            continue
        lat, lon, alt = lat[:n], lon[:n], alt[:n]
        ok = (np.isfinite(lat) & np.isfinite(lon) & np.isfinite(alt)
              & (np.abs(lat) <= 90.0) & (np.abs(lon) <= 180.0)
              & ~((np.abs(lat) < 1e-7) & (np.abs(lon) < 1e-7)))
        lat, lon, alt = lat[ok], lon[ok], alt[ok]
        if lat.size < 2:
            continue
        stride = max(1, int(math.ceil(lat.size / max(100, int(max_points)))))
        if stride > 1:
            sel = np.arange(0, lat.size, stride)
            if sel[-1] != lat.size - 1:
                sel = np.append(sel, lat.size - 1)
            lat, lon, alt = lat[sel], lon[sel], alt[sel]

        color_hex = str(item.get("color") or "#ff4d4f")
        sid = f"track_{idx}"
        _add_style(doc, sid, kml_color(color_hex, 0.95), width=3.0,
                   poly_color=kml_color(color_hex, 0.22) if extrude else None)
        pm = ET.SubElement(folder_tr, "Placemark")
        ET.SubElement(pm, "name").text = str(item.get("label") or item.get("key") or f"Track {idx + 1}")
        ET.SubElement(pm, "styleUrl").text = f"#{sid}"
        ls = ET.SubElement(pm, "LineString")
        ET.SubElement(ls, "extrude").text = "1" if extrude else "0"
        ET.SubElement(ls, "tessellate").text = "1"
        ET.SubElement(ls, "altitudeMode").text = alt_mode
        coords = " ".join(f"{lo:.7f},{la:.7f},{al:.2f}"
                          for la, lo, al in zip(lat, lon, alt))
        ET.SubElement(ls, "coordinates").text = coords

        # 起飞/降落点标牌（仅对主轨迹或首条轨迹）
        if idx == 0 or bool(item.get("primary")):
            for title, p_idx in (("起飞点", 0), ("降落点", -1)):
                mk = ET.SubElement(folder_tr, "Placemark")
                ET.SubElement(mk, "name").text = title
                pt = ET.SubElement(mk, "Point")
                ET.SubElement(pt, "altitudeMode").text = alt_mode
                ET.SubElement(pt, "coordinates").text = (
                    f"{lon[p_idx]:.7f},{lat[p_idx]:.7f},{alt[p_idx]:.2f}"
                )

    # 规划航线（CMD）
    wp_valid = []
    for wp in (waypoints or ()):
        try:
            la = float(wp.get("lat"))
            lo = float(wp.get("lon"))
            al = float(wp.get("alt", 0.0))
        except (TypeError, ValueError):
            continue
        if _valid_lla(la, lo, al):
            wp_valid.append((la, lo, al, wp))
    if wp_valid:
        folder_wp = ET.SubElement(doc, "Folder")
        ET.SubElement(folder_wp, "name").text = "规划航线 (CMD)"
        if len(wp_valid) >= 2:
            pm = ET.SubElement(folder_wp, "Placemark")
            ET.SubElement(pm, "name").text = "规划航线"
            ET.SubElement(pm, "styleUrl").text = "#wp_line"
            ls = ET.SubElement(pm, "LineString")
            ET.SubElement(ls, "altitudeMode").text = alt_mode
            ET.SubElement(ls, "coordinates").text = " ".join(
                f"{lo:.7f},{la:.7f},{al:.2f}" for la, lo, al, _ in wp_valid
            )
        for i, (la, lo, al, wp) in enumerate(wp_valid, 1):
            pm = ET.SubElement(folder_wp, "Placemark")
            seq = wp.get("seq", i)
            ET.SubElement(pm, "name").text = f"WP#{seq}"
            pt = ET.SubElement(pm, "Point")
            ET.SubElement(pt, "extrude").text = "1"
            ET.SubElement(pt, "altitudeMode").text = alt_mode
            ET.SubElement(pt, "coordinates").text = f"{lo:.7f},{la:.7f},{al:.2f}"

    # 告警/事件点
    ev_valid = []
    for ev in (events or ()):
        try:
            la = float(ev.get("lat"))
            lo = float(ev.get("lon"))
            al = float(ev.get("alt", 0.0))
        except (TypeError, ValueError):
            continue
        if _valid_lla(la, lo, al):
            ev_valid.append((la, lo, al, ev))
    if ev_valid:
        folder_ev = ET.SubElement(doc, "Folder")
        ET.SubElement(folder_ev, "name").text = "事件与告警"
        for la, lo, al, ev in ev_valid:
            pm = ET.SubElement(folder_ev, "Placemark")
            ET.SubElement(pm, "name").text = str(ev.get("text") or ev.get("kind") or "事件")
            if ev.get("t") is not None:
                ET.SubElement(pm, "description").text = f"t={float(ev['t']):.2f}s ({ev.get('severity', 'info')})"
            ET.SubElement(pm, "styleUrl").text = "#event_pin"
            pt = ET.SubElement(pm, "Point")
            ET.SubElement(pt, "altitudeMode").text = alt_mode
            ET.SubElement(pt, "coordinates").text = f"{lo:.7f},{la:.7f},{al:.2f}"

    ET.indent(kml, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(kml, encoding="unicode")


def export_kml(path: str | Path, tracks: Sequence[dict[str, Any]], **kwargs: Any) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_kml(tracks, **kwargs), encoding="utf-8")
    return out


def export_kmz(path: str | Path, tracks: Sequence[dict[str, Any]], **kwargs: Any) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    xml_text = build_kml(tracks, **kwargs)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", xml_text.encode("utf-8"))
    return out
