# -*- coding: utf-8 -*-
"""_dem —— Terrarium DEM 高程瓦片：异步拉取、RGB 解码、磁盘缓存、离线回退。

为什么单独一个模块而不是塞进 ``_tiles``：
* 影像瓦片要的是 ``QPixmap``（直接贴图），DEM 要的是**高程数组**（参与几何计算）；
* DEM 的缩放级、并发、内存容量都与底图不同，混在一个 ``TileStore`` 里会互相挤 LRU；
* 但网络/磁盘/失败退避这套逻辑已经成熟，所以内部**复用** :class:`TileStore`，
  只是把回调里的 QPixmap 再解码成 ``float32`` 高程。

Terrarium 编码（Mapzen/AWS 公开格式，免费、免 Key）：

    elevation(m) = (R * 256 + G + B / 256) - 32768

解码失败、离线、瓦片 404 一律返回 ``None``/NaN，由上层退回平面地面，
**绝不阻塞 GUI 线程、绝不抛异常**。
"""
from __future__ import annotations

import logging
import math
import os
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional

import numpy as np
from PySide6 import QtCore, QtGui

from . import _tilemath as tm
from ._tiles import TileSource, TileStore, default_cache_dir

log = logging.getLogger(__name__)

DEM_SOURCE_NAME = "terrarium_dem"
DEFAULT_DEM_URL = ("https://s3.amazonaws.com/elevation-tiles-prod/"
                   "terrarium/{z}/{x}/{y}.png")
DEM_ATTRIBUTION = "© Mapzen / AWS Terrain Tiles（Terrarium DEM，WGS-84）"
DEM_MIN_ZOOM = 1
DEM_MAX_ZOOM = 15
TERRARIUM_OFFSET = 32768.0

__all__ = [
    "DEM_SOURCE_NAME", "DEFAULT_DEM_URL", "DEM_ATTRIBUTION",
    "TERRARIUM_OFFSET", "DemCoverage", "DemStore", "make_source",
    "decode_terrarium_image", "decode_terrarium_bytes",
    "dem_range_for_bbox", "sample_height", "pick_reference",
    "terrain_relief", "dem_cache_dir", "dem_cache_usage",
]


def dem_cache_dir() -> str:
    """DEM 磁盘缓存目录（与影像瓦片同级，绝不写日志目录）。"""
    env = os.environ.get("APMLOG_DEMCACHE")
    if env:
        return env
    return os.path.join(default_cache_dir(), "dem")


def dem_cache_usage(root: Optional[str] = None) -> tuple[int, int]:
    """(文件数, 字节数)；目录不存在返回 (0, 0)。"""
    base = root or dem_cache_dir()
    n = total = 0
    try:
        for dirpath, _dirs, files in os.walk(base):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(dirpath, name))
                    n += 1
                except OSError:
                    pass
    except OSError:
        pass
    return n, total


def make_source(url_template: str = DEFAULT_DEM_URL,
                name: str = DEM_SOURCE_NAME) -> TileSource:
    """构造 Terrarium 源。URL 模板必须含 {z}/{x}/{y}，否则退回默认。"""
    u = str(url_template or "").strip()
    if not all(t in u for t in ("{z}", "{x}", "{y}")):
        u = DEFAULT_DEM_URL
    return TileSource(name=name, url_template=u, attribution=DEM_ATTRIBUTION,
                      datum="WGS84", kind="dem", min_zoom=DEM_MIN_ZOOM,
                      max_zoom=DEM_MAX_ZOOM)


def decode_terrarium_image(img: QtGui.QImage) -> np.ndarray:
    """QImage → 米制高程 float32 (H, W)。空图返回空数组。"""
    if img is None or img.isNull() or img.width() <= 0 or img.height() <= 0:
        return np.empty((0, 0), dtype=np.float32)
    try:
        im = img.convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
        w, h = int(im.width()), int(im.height())
        buf = im.constBits()
        if buf is None:
            return np.empty((0, 0), dtype=np.float32)
        raw = np.frombuffer(buf, dtype=np.uint8)
        need = int(im.bytesPerLine()) * h
        if raw.size < need:
            return np.empty((0, 0), dtype=np.float32)
        rows = raw[:need].reshape(h, int(im.bytesPerLine()))
        rgba = rows[:, : w * 4].reshape(h, w, 4)
        r = rgba[:, :, 0].astype(np.float32)
        g = rgba[:, :, 1].astype(np.float32)
        b = rgba[:, :, 2].astype(np.float32)
        return (r * 256.0 + g + b / 256.0) - TERRARIUM_OFFSET
    except Exception as exc:                       # noqa: BLE001 坏图只当没有
        log.debug("Terrarium 解码失败: %s", exc)
        return np.empty((0, 0), dtype=np.float32)


def decode_terrarium_bytes(data: bytes) -> np.ndarray:
    """PNG/JPEG 字节 → 高程数组（自测与离线样例用）。"""
    if not data:
        return np.empty((0, 0), dtype=np.float32)
    img = QtGui.QImage()
    if not img.loadFromData(bytes(data)):
        return np.empty((0, 0), dtype=np.float32)
    return decode_terrarium_image(img)


@dataclass(frozen=True)
class DemCoverage:
    """一块 DEM 覆盖范围：z 级 + 瓦片行列范围。"""

    z: int
    x0: int
    y0: int
    cols: int
    rows: int

    @property
    def width_px(self) -> int:
        return int(self.cols) * tm.TILE_SIZE

    @property
    def height_px(self) -> int:
        return int(self.rows) * tm.TILE_SIZE

    def key(self) -> tuple:
        return (self.z, self.x0, self.y0, self.cols, self.rows)


def dem_range_for_bbox(lat0: float, lat1: float, lon0: float, lon1: float,
                       max_tiles: int = 36, max_zoom: int = DEM_MAX_ZOOM) -> DemCoverage:
    """按经纬度包围盒选一个「瓦片数不超过 max_tiles」的 z 级。"""
    la0, la1 = sorted((float(lat0), float(lat1)))
    lo0, lo1 = sorted((float(lon0), float(lon1)))
    z_max = max(DEM_MIN_ZOOM, min(DEM_MAX_ZOOM, int(max_zoom)))
    z = z_max
    while z > DEM_MIN_ZOOM:
        x0, y0, _fx, _fy = tm.lonlat_to_tile(la0, lo0, z)
        x1, y1, _fx, _fy = tm.lonlat_to_tile(la1, lo1, z)
        x0, x1 = sorted((int(x0), int(x1)))
        y0, y1 = sorted((int(y0), int(y1)))
        cols, rows = x1 - x0 + 1, y1 - y0 + 1
        if cols * rows <= max(1, int(max_tiles)):
            return DemCoverage(z=z, x0=x0, y0=y0, cols=cols, rows=rows)
        z -= 1
    x0, y0, _fx, _fy = tm.lonlat_to_tile(la0, lo0, DEM_MIN_ZOOM)
    x1, y1, _fx, _fy = tm.lonlat_to_tile(la1, lo1, DEM_MIN_ZOOM)
    x0, x1 = sorted((int(x0), int(x1)))
    y0, y1 = sorted((int(y0), int(y1)))
    return DemCoverage(z=DEM_MIN_ZOOM, x0=x0, y0=y0,
                       cols=x1 - x0 + 1, rows=y1 - y0 + 1)


def _global_px(lat: float, lon: float, z: int) -> tuple[float, float]:
    n = float(tm.TILE_SIZE * (1 << int(z)))
    x = (float(tm.clamp_lon(lon)) + 180.0) / 360.0 * n
    y = float(tm.lat_toMercatorY(float(tm.clamp_lat(lat)))) * n
    return x, y


def sample_height(heights: Optional[np.ndarray], cov: Optional[DemCoverage],
                  lat: float, lon: float) -> float:
    """双线性采样高程；越界/空洞/无数据一律返回 NaN。"""
    if heights is None or cov is None or heights.size == 0:
        return float("nan")
    try:
        px, py = _global_px(lat, lon, cov.z)
    except Exception:                              # noqa: BLE001
        return float("nan")
    x = px - cov.x0 * tm.TILE_SIZE
    y = py - cov.y0 * tm.TILE_SIZE
    h, w = heights.shape[:2]
    if not (0.0 <= x <= w - 1.0 and 0.0 <= y <= h - 1.0):
        return float("nan")
    x0 = int(math.floor(x))
    y0 = int(math.floor(y))
    x1 = min(w - 1, x0 + 1)
    y1 = min(h - 1, y0 + 1)
    fx, fy = x - x0, y - y0
    v00 = float(heights[y0, x0])
    v10 = float(heights[y0, x1])
    v01 = float(heights[y1, x0])
    v11 = float(heights[y1, x1])
    if not all(math.isfinite(v) for v in (v00, v10, v01, v11)):
        # 边缘只缺一角时退最近邻，整块缺失才放弃
        for v, wt in ((v00, (1 - fx) * (1 - fy)), (v10, fx * (1 - fy)),
                      (v01, (1 - fx) * fy), (v11, fx * fy)):
            if math.isfinite(v) and wt > 0.25:
                return v
        return float("nan")
    top = v00 * (1 - fx) + v10 * fx
    bot = v01 * (1 - fx) + v11 * fx
    return top * (1 - fy) + bot * fy


def pick_reference(heights: Optional[np.ndarray], cov: Optional[DemCoverage],
                   origin: tuple[float, float], anchor: bool = True) -> float:
    """起飞点贴地锚定的参考高程。

    * ``anchor=True`` 且 Home 有经纬度：取 Home 处 DEM 高程；
    * 否则取整块 DEM 的有限值中位数（比均值抗异常瓦片）。
    无可用数据返回 0.0（等价于平面地面）。
    """
    if heights is None or cov is None or heights.size == 0:
        return 0.0
    finite = heights[np.isfinite(heights)]
    if finite.size == 0:
        return 0.0
    if anchor:
        la, lo = origin
        if math.isfinite(la) and math.isfinite(lo):
            h = sample_height(heights, cov, la, lo)
            if math.isfinite(h):
                return float(h)
    try:
        return float(np.median(finite))
    except Exception:                              # noqa: BLE001
        return 0.0


def terrain_relief(heights: Optional[np.ndarray], cov: Optional[DemCoverage],
                   lat: float, lon: float, reference: float,
                   exaggeration: float = 1.0, z_offset: float = 0.0) -> float:
    """某点相对参考面的地形高度（米，已乘夸张倍率并加 Z 偏移）。

    无 DEM 数据返回 ``0.0`` —— 上层据此画平面地面，不会出现 NaN 顶点。
    """
    h = sample_height(heights, cov, lat, lon)
    if not math.isfinite(h):
        return 0.0
    ex = max(0.2, min(10.0, float(exaggeration)))
    off = max(-500.0, min(500.0, float(z_offset)))
    return (float(h) - float(reference)) * ex + off


class DemStore(QtCore.QObject):
    """Terrarium DEM 仓库：内存数组 LRU + TileStore 的磁盘/网络层。

    信号：
        tileDecoded(z, x, y, heights)   heights 为 float32 (256,256) 米制高程
        tileFailed(z, x, y, reason)
    """

    tileDecoded = QtCore.Signal(int, int, int, object)
    tileFailed = QtCore.Signal(int, int, int, str)

    def __init__(self, cache_dir: Optional[str] = None,
                 parent: Optional[QtCore.QObject] = None,
                 max_concurrent: int = 4, mem_capacity: int = 64) -> None:
        super().__init__(parent)
        self._cache_dir = cache_dir or dem_cache_dir()
        self._tiles = TileStore(cache_dir=self._cache_dir,
                                max_concurrent=max_concurrent,
                                mem_capacity=128, parent=self)
        self._src = make_source()
        self._tiles.register_source(self._src)
        self._tiles.tile_ready.connect(self._on_tile_ready)
        self._mem: OrderedDict[tuple[int, int, int], np.ndarray] = OrderedDict()
        self._capacity = max(8, int(mem_capacity))
        self._stopping = False

    # ---------------------------------------------------------------- 配置
    @property
    def cache_dir(self) -> str:
        return self._cache_dir

    @property
    def source(self) -> TileSource:
        return self._src

    @property
    def url_template(self) -> str:
        return self._src.url_template

    def set_url(self, url_template: str) -> None:
        """切换 DEM 源 URL（设置页可能改）；内存缓存作废，磁盘按源名复用。"""
        src = make_source(url_template)
        if src.url_template == self._src.url_template:
            return
        self._src = src
        self._tiles.register_source(src)
        self._mem.clear()
        self._tiles.clear_failures()
        log.info("DEM 源切换：%s", src.url_template)

    def set_online(self, online: Optional[bool]) -> None:
        """None=自动，False=强制离线（与影像瓦片一致，自测用）。"""
        self._tiles.set_online(online)

    @property
    def stats(self) -> dict:
        return dict(self._tiles.stats)

    # ---------------------------------------------------------------- 取数
    def _mem_get(self, key: tuple[int, int, int]) -> Optional[np.ndarray]:
        h = self._mem.get(key)
        if h is not None:
            self._mem.move_to_end(key)
        return h

    def _mem_put(self, key: tuple[int, int, int], heights: np.ndarray) -> None:
        if heights is None or heights.size == 0:
            return
        self._mem[key] = heights
        self._mem.move_to_end(key)
        while len(self._mem) > self._capacity:
            self._mem.popitem(last=False)

    def cached(self, z: int, x: int, y: int) -> Optional[np.ndarray]:
        key = (int(z), int(x), int(y))
        h = self._mem_get(key)
        if h is not None:
            return h
        try:
            pm, _src = self._tiles.cached((self._src.name, key[0], key[1], key[2]))
        except Exception:                          # noqa: BLE001
            pm = None
        if pm is None or pm.isNull():
            return None
        h = decode_terrarium_image(pm.toImage())
        if h.size == 0:
            return None
        self._mem_put(key, h)
        return h

    def request(self, z: int, x: int, y: int) -> Optional[np.ndarray]:
        """命中缓存同步返回高程；否则排队异步拉取并返回 None。"""
        z, x, y = int(z), int(x), int(y)
        h = self.cached(z, x, y)
        if h is not None:
            return h
        try:
            self._tiles.request(self._src, z, x, y)
        except Exception as exc:                   # noqa: BLE001
            log.debug("DEM 请求失败 %s/%s/%s: %s", z, x, y, exc)
        return None

    def _on_tile_ready(self, name: str, z: int, x: int, y: int,
                       pm: QtGui.QPixmap) -> None:
        if self._stopping or name != self._src.name:
            return
        if pm is None or pm.isNull():
            self.tileFailed.emit(int(z), int(x), int(y), "空瓦片/离线/HTTP 错误")
            return
        h = decode_terrarium_image(pm.toImage())
        if h.size == 0:
            self.tileFailed.emit(int(z), int(x), int(y), "解码失败")
            return
        self._mem_put((int(z), int(x), int(y)), h)
        self.tileDecoded.emit(int(z), int(x), int(y), h)

    def shutdown(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        try:
            self._tiles.tile_ready.disconnect(self._on_tile_ready)
        except (RuntimeError, TypeError):
            pass
        self._tiles.shutdown()
        self._mem.clear()
