# -*- coding: utf-8 -*-
"""apmlog.ui.motion —— 现代 UI 动效组件与微交互套件（纯 PySide6，零外部依赖）。

包含：
- :func:`animations_enabled`：在 ``offscreen`` / ``APMLOG_NO_ANIM=1`` 下自动切为即时完成，
  保证自动化测试与无头截图零抖动、零超时；
- :class:`SegmentedNavBar`：带平滑滑动高亮胶囊与告警角标的现代分段导航条；
- :class:`CollapsibleSidebar`：支持平滑滑入/收起（OutCubic 220ms）的左侧抽屉容器；
- :class:`SpinnerRing`：60fps 航电风格旋转加载环；
- :func:`fade_in`：安全的一次性淡入（结束后自动卸载 QGraphicsOpacityEffect，绝不残留）；
- :class:`Camera3DFly`：3D 轨道相机视角平滑缓动飞越控制器（最短角插值，鼠标拖拽即打断）。
"""
from __future__ import annotations

import math
import os
from typing import Callable, Optional, Sequence

from PySide6 import QtCore, QtGui, QtWidgets

from ._font import ui_font

__all__ = [
    "animations_enabled",
    "SegmentedNavBar",
    "CollapsibleSidebar",
    "SpinnerRing",
    "fade_in",
    "Camera3DFly",
]


def animations_enabled() -> bool:
    """在真实桌面窗口默认开启动效；无头/自检/显式关闭时立即完成。"""
    if os.environ.get("APMLOG_NO_ANIM", "").strip().lower() in ("1", "true", "yes"):
        return False
    if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() in ("offscreen", "minimal"):
        return False
    return True


def fade_in(widget: QtWidgets.QWidget, duration_ms: int = 160) -> None:
    """对轻量浮层做一次性平滑淡入，结束后立即移除 Effect 避免影响渲染性能。

    注意：不要对 QOpenGLWidget 或 pyqtgraph 画布调用本函数。
    """
    if not animations_enabled() or duration_ms <= 0 or widget is None:
        return
    try:
        eff = QtWidgets.QGraphicsOpacityEffect(widget)
        eff.setOpacity(0.0)
        widget.setGraphicsEffect(eff)
        anim = QtCore.QPropertyAnimation(eff, b"opacity", widget)
        anim.setDuration(int(duration_ms))
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)

        def _cleanup() -> None:
            try:
                if widget.graphicsEffect() is eff:
                    widget.setGraphicsEffect(None)
            except RuntimeError:
                pass

        anim.finished.connect(_cleanup)
        widget._fade_anim = anim  # type: ignore[attr-defined]
        anim.start(QtCore.QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# 旋转加载环（航电风）
# --------------------------------------------------------------------------- #
class SpinnerRing(QtWidgets.QWidget):
    """平滑旋转的圆弧加载环，颜色自动跟随当前主题强调色。"""

    def __init__(self, size: int = 38, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._size = int(size)
        self._angle = 0.0
        self.setFixedSize(self._size, self._size)
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    def start(self) -> None:
        if animations_enabled() and not self._timer.isActive():
            self._timer.start()

    def stop(self) -> None:
        if self._timer.isActive():
            self._timer.stop()

    def _tick(self) -> None:
        self._angle = (self._angle + 7.5) % 360.0
        self.update()

    def paintEvent(self, ev: QtGui.QPaintEvent) -> None:  # noqa: N802
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        try:
            accent = self.palette().color(QtGui.QPalette.ColorRole.Highlight)
            if not accent.isValid():
                accent = QtGui.QColor("#38bdf8")
            track = QtGui.QColor(accent)
            track.setAlpha(45)
            pad = 4.0
            rect = QtCore.QRectF(pad, pad, self.width() - 2 * pad, self.height() - 2 * pad)

            pen_bg = QtGui.QPen(track, 3.2, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap)
            p.setPen(pen_bg)
            p.drawEllipse(rect)

            pen_fg = QtGui.QPen(accent, 3.2, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap)
            p.setPen(pen_fg)
            p.drawArc(rect, int((-self._angle) * 16), -110 * 16)
        finally:
            p.end()


# --------------------------------------------------------------------------- #
# 顶部平滑滑动胶囊分段导航栏
# --------------------------------------------------------------------------- #
class SegmentedNavBar(QtWidgets.QWidget):
    """现代分段导航条：带滑动高亮胶囊与可选语义角标，与 QTabWidget 1:1 双向同步。"""

    indexClicked = QtCore.Signal(int)

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("SegmentedNavBar")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, False)
        self._items: list[str] = []
        self._badges: dict[int, tuple[str, str]] = {}
        self._buttons: list[QtWidgets.QPushButton] = []
        self._current: int = 0
        self._pill_rect = QtCore.QRectF()
        self._anim: Optional[QtCore.QVariantAnimation] = None

        self._lay = QtWidgets.QHBoxLayout(self)
        self._lay.setContentsMargins(4, 3, 4, 3)
        self._lay.setSpacing(2)
        self.setFixedHeight(34)

    def set_items(self, titles: Sequence[str], current: int = 0) -> None:
        clean = [str(t) for t in titles]
        if clean == self._items:
            self.set_current(current, animate=False)
            return
        self._items = clean
        for b in self._buttons:
            b.setParent(None)
            b.deleteLater()
        self._buttons = []

        for idx, title in enumerate(self._items):
            btn = QtWidgets.QPushButton(title, self)
            btn.setObjectName("NavPillButton")
            btn.setFlat(True)
            btn.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
            btn.setFont(ui_font(9.0))
            btn.setFixedHeight(26)
            btn.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
            btn.clicked.connect(lambda _c=False, i=idx: self._on_btn(i))
            self._lay.addWidget(btn)
            self._buttons.append(btn)

        self._current = max(0, min(int(current), max(0, len(self._buttons) - 1)))
        self._refresh_button_states()
        self.adjustSize()
        QtCore.QTimer.singleShot(0, lambda: self._snap_pill(animate=False))

    def set_badge(self, index: int, text: str, color: str = "#ef4444") -> None:
        """为指定页签显示角标（如告警数量），传空字符串隐藏。"""
        if text:
            self._badges[int(index)] = (str(text), str(color))
        else:
            self._badges.pop(int(index), None)
        if 0 <= index < len(self._buttons):
            base = self._items[index]
            b = self._badges.get(index)
            self._buttons[index].setText(f"{base}  {b[0]}" if b else base)
            self.adjustSize()
            QtCore.QTimer.singleShot(0, lambda: self._snap_pill(animate=False))
        self.update()

    def set_current(self, index: int, animate: bool = True) -> None:
        if not self._buttons:
            self._current = 0
            return
        idx = max(0, min(int(index), len(self._buttons) - 1))
        changed = idx != self._current
        self._current = idx
        self._refresh_button_states()
        self._snap_pill(animate=(animate and changed and animations_enabled()))

    def current_index(self) -> int:
        return self._current

    def _on_btn(self, idx: int) -> None:
        self.set_current(idx, animate=True)
        self.indexClicked.emit(idx)

    def _refresh_button_states(self) -> None:
        for i, btn in enumerate(self._buttons):
            active = (i == self._current)
            btn.setProperty("active", active)
            f = ui_font(9.0, bold=active)
            btn.setFont(f)
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _target_pill_rect(self) -> QtCore.QRectF:
        if 0 <= self._current < len(self._buttons):
            g = self._buttons[self._current].geometry()
            if g.width() > 0:
                return QtCore.QRectF(g)
        return QtCore.QRectF()

    def _stop_anim(self) -> None:
        anim = self._anim
        self._anim = None
        if anim is not None:
            try:
                anim.stop()
            except RuntimeError:
                pass

    def _snap_pill(self, animate: bool) -> None:
        target = self._target_pill_rect()
        if target.isEmpty():
            return
        if not animate or self._pill_rect.isEmpty():
            self._stop_anim()
            self._pill_rect = target
            self.update()
            return
        self._stop_anim()
        anim = QtCore.QVariantAnimation(self)
        anim.setDuration(200)
        anim.setStartValue(self._pill_rect)
        anim.setEndValue(target)
        anim.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)
        anim.valueChanged.connect(self._on_pill_step)
        anim.finished.connect(lambda a=anim: setattr(self, "_anim", None) if self._anim is a else None)
        self._anim = anim
        anim.start(QtCore.QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)

    def _on_pill_step(self, val: object) -> None:
        if isinstance(val, QtCore.QRectF):
            self._pill_rect = val
            self.update()

    def resizeEvent(self, ev: QtGui.QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(ev)
        self._snap_pill(animate=False)

    def showEvent(self, ev: QtGui.QShowEvent) -> None:  # noqa: N802
        super().showEvent(ev)
        QtCore.QTimer.singleShot(0, lambda: self._snap_pill(animate=False))

    def paintEvent(self, ev: QtGui.QPaintEvent) -> None:  # noqa: N802
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        try:
            pal = self.palette()
            win = pal.color(QtGui.QPalette.ColorRole.Window)
            base = pal.color(QtGui.QPalette.ColorRole.Base)
            accent = pal.color(QtGui.QPalette.ColorRole.Highlight)
            dark = (0.2126 * win.red() + 0.7152 * win.green() + 0.0722 * win.blue()) < 128

            # 槽底（轻微内凹胶囊）
            tray_bg = QtGui.QColor(0, 0, 0, 68) if dark else QtGui.QColor(15, 23, 42, 16)
            tray_bd = QtGui.QColor(255, 255, 255, 22) if dark else QtGui.QColor(15, 23, 42, 24)
            outer = QtCore.QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            p.setPen(QtGui.QPen(tray_bd, 1.0))
            p.setBrush(tray_bg)
            p.drawRoundedRect(outer, 9.0, 9.0)

            # 滑动高亮胶囊
            pr = self._pill_rect if not self._pill_rect.isEmpty() else self._target_pill_rect()
            if not pr.isEmpty():
                pill_bg = QtGui.QColor(accent)
                pill_bg.setAlpha(46 if dark else 34)
                pill_bd = QtGui.QColor(accent)
                pill_bd.setAlpha(155 if dark else 135)
                if not dark:
                    # 浅色下用白底抬升 + 强调描边，层次更利落
                    p.setBrush(base)
                    p.setPen(QtGui.QPen(pill_bd, 1.1))
                    p.drawRoundedRect(pr.adjusted(0.5, 0.5, -0.5, -0.5), 7.0, 7.0)
                else:
                    p.setBrush(pill_bg)
                    p.setPen(QtGui.QPen(pill_bd, 1.0))
                    p.drawRoundedRect(pr.adjusted(0.5, 0.5, -0.5, -0.5), 7.0, 7.0)
        finally:
            p.end()


# --------------------------------------------------------------------------- #
# 可平滑收起/展开的左侧抽屉容器
# --------------------------------------------------------------------------- #
class CollapsibleSidebar(QtWidgets.QWidget):
    """包住左侧日志与通道列表，支持一键平滑折叠/展开（OutCubic 220ms）。"""

    collapsedChanged = QtCore.Signal(bool)

    def __init__(self, content: QtWidgets.QWidget,
                 default_width: int = 300,
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("SidebarCard")
        self._content = content
        self._collapsed = False
        self._expanded_w = int(default_width)
        self._anim: Optional[QtCore.QVariantAnimation] = None

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 4, 6)
        lay.setSpacing(6)
        lay.addWidget(content, 1)
        self.setMinimumWidth(0)
        self.setMaximumWidth(16777215)

    def is_collapsed(self) -> bool:
        return self._collapsed

    def toggle(self) -> None:
        self.set_collapsed(not self._collapsed)

    def set_collapsed(self, collapsed: bool, animate: bool = True) -> None:
        want = bool(collapsed)
        if want == self._collapsed:
            return
        if want and self.width() >= 140:
            self._expanded_w = int(self.width())
        self._collapsed = want

        if self._anim is not None:
            try:
                self._anim.stop()
            except RuntimeError:
                pass
            self._anim = None

        start_w = int(self.width()) if self.isVisible() else (self._expanded_w if want else 0)
        end_w = 0 if want else max(220, self._expanded_w)

        if not animate or not animations_enabled() or not self.isVisible():
            self._apply_width(end_w, final=True)
            self.collapsedChanged.emit(self._collapsed)
            return

        if not want:
            self.show()
            self._content.show()
        anim = QtCore.QVariantAnimation(self)
        anim.setDuration(220)
        anim.setStartValue(float(start_w))
        anim.setEndValue(float(end_w))
        anim.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)
        anim.valueChanged.connect(lambda v: self._apply_width(int(round(float(v))), final=False))

        def _done(a=anim) -> None:
            if self._anim is a:
                self._anim = None
            self._apply_width(end_w, final=True)

        anim.finished.connect(_done)
        self._anim = anim
        anim.start(QtCore.QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)
        self.collapsedChanged.emit(self._collapsed)

    def _apply_width(self, w: int, final: bool) -> None:
        if final:
            if self._collapsed:
                self.setMaximumWidth(0)
                self._content.hide()
                self.hide()
            else:
                self.setMaximumWidth(16777215)
                self._content.show()
                self.show()
                parent = self.parentWidget()
                if isinstance(parent, QtWidgets.QSplitter) and parent.count() >= 2:
                    tot = sum(parent.sizes()) or max(900, parent.width())
                    ew = min(max(220, self._expanded_w), max(220, tot - 360))
                    parent.setSizes([ew, max(360, tot - ew)])
        else:
            self.setMaximumWidth(max(0, w))


# --------------------------------------------------------------------------- #
# 3D 相机平滑飞越控制器（OutCubic 最短角插值）
# --------------------------------------------------------------------------- #
class Camera3DFly(QtCore.QObject):
    """对 OrbitCamera 的 (yaw, pitch, distance, target) 做 60fps 缓动飞越。"""

    def __init__(self, parent: Optional[QtCore.QObject] = None) -> None:
        super().__init__(parent)
        self._anim: Optional[QtCore.QVariantAnimation] = None

    def stop(self) -> None:
        if self._anim is not None:
            try:
                self._anim.stop()
            except RuntimeError:
                pass
            self._anim = None

    def fly(
        self,
        cam: object,
        *,
        yaw: float,
        pitch: float,
        distance: float,
        target: Sequence[float],
        on_step: Callable[[], None],
        duration_ms: int = 300,
    ) -> None:
        self.stop()
        if not animations_enabled() or duration_ms <= 0:
            cam.yaw = float(yaw)          # type: ignore[attr-defined]
            cam.pitch = float(pitch)      # type: ignore[attr-defined]
            cam.distance = float(distance)  # type: ignore[attr-defined]
            cam.target = [float(target[0]), float(target[1]), float(target[2])]  # type: ignore[attr-defined]
            on_step()
            return

        y0 = float(getattr(cam, "yaw", 0.0))
        p0 = float(getattr(cam, "pitch", 32.0))
        d0 = float(getattr(cam, "distance", 200.0))
        t0 = list(getattr(cam, "target", [0.0, 0.0, 0.0]))

        # 最短角差 (-180..+180)，避免从 170° 转到 -170° 绕一大圈
        dy = ((float(yaw) - y0 + 180.0) % 360.0) - 180.0
        dp = float(pitch) - p0
        dd = float(distance) - d0
        dt = [float(target[i]) - float(t0[i]) for i in range(3)]

        anim = QtCore.QVariantAnimation(self)
        anim.setDuration(int(duration_ms))
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)

        def _apply(val: object) -> None:
            u = float(val)
            cam.yaw = y0 + dy * u          # type: ignore[attr-defined]
            cam.pitch = p0 + dp * u        # type: ignore[attr-defined]
            cam.distance = max(1.0, d0 + dd * u)  # type: ignore[attr-defined]
            cam.target = [t0[i] + dt[i] * u for i in range(3)]  # type: ignore[attr-defined]
            on_step()

        anim.valueChanged.connect(_apply)
        anim.finished.connect(lambda: setattr(self, "_anim", None))
        self._anim = anim
        anim.start(QtCore.QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)
