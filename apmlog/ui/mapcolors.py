# -*- coding: utf-8 -*-
"""mapcolors —— 地图/3D 共用的色带与严重度配色。

原来这两个函数长在 ``trackmap.py`` 里，3D 视图要用就得反向 import 2D 组件，
会形成 ``trackmap → trackmap3d → trackmap`` 的循环。抽到这里的独立模块后，
两侧都只依赖本模块；``trackmap`` 依旧按原名导出 ``ramp_color`` / ``sev_color`` /
``TRACK_FALLBACK_COLOR`` / ``SEV_COLORS``，既有调用方与测试不受影响。
"""
from __future__ import annotations

import math

from PySide6 import QtGui

__all__ = ["SEV_COLORS", "TRACK_FALLBACK_COLOR", "ramp_color", "sev_color"]

#: 严重度配色（与 model.SEVERITY_LEVELS 对应）
SEV_COLORS: dict[str, str] = {
    "info": "#4ea1ff", "hint": "#ffd166", "warn": "#f4a259",
    "error": "#e76f51", "critical": "#d62828",
}
#: nan / 无有效值时的兜底色（高对比青绿）
TRACK_FALLBACK_COLOR = "#00e5ff"

_RAMP: tuple[tuple[float, tuple[int, int, int]], ...] = (
    (0.00, (44, 123, 182)), (0.25, (171, 217, 233)), (0.50, (255, 255, 191)),
    (0.75, (253, 174, 97)), (1.00, (215, 25, 28)),
)


def ramp_color(v: float) -> QtGui.QColor:
    """[0,1] → 蓝→青→黄→橙→红；nan 返回高对比青绿。"""
    if not math.isfinite(v):
        return QtGui.QColor(TRACK_FALLBACK_COLOR)
    x = min(1.0, max(0.0, v))
    for (p0, c0), (p1, c1) in zip(_RAMP, _RAMP[1:]):
        if p0 <= x <= p1:
            f = 0.0 if p1 == p0 else (x - p0) / (p1 - p0)
            return QtGui.QColor(int(c0[0] + (c1[0] - c0[0]) * f),
                                int(c0[1] + (c1[1] - c0[1]) * f),
                                int(c0[2] + (c1[2] - c0[2]) * f))
    return QtGui.QColor(_RAMP[-1][1])


def sev_color(sev: str) -> QtGui.QColor:
    return QtGui.QColor(SEV_COLORS.get(str(sev), "#b0b8bf"))
