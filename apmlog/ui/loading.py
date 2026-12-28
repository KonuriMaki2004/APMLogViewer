"""日志加载遮罩：盖在右侧标签区上的「正在读取日志」现代动态进度面板。

行为约定：
* 底色跟随主题（QPalette Window，完全不透明，避免透出上一份日志残影）；
* 内嵌 60fps 航电旋转加载环 + 宽进度条 + 阶段提示；
* 延迟 ``SHOW_DELAY_MS`` 显示，命中缓存（~10ms）全程不白闪。
"""

from __future__ import annotations

from typing import Optional

from PySide6 import QtCore, QtGui, QtWidgets

from apmlog.ui._font import ui_font
from apmlog.ui.motion import SpinnerRing, fade_in

#: 标题文案（用户指定的原话）
TITLE = "正在读取日志"
#: 延迟显示，避免缓存命中时的白闪
SHOW_DELAY_MS = 180
#: 进度条占遮罩宽度的比例与下限
BAR_WIDTH_RATIO = 0.62
BAR_MIN_WIDTH = 320
BAR_EDGE_MARGIN = 48
BAR_HEIGHT = 36
#: 字号：标题 > 百分比 > 阶段说明
TITLE_PT = 15.0
PCT_PT = 14.0
PHASE_PT = 10.0


class LoadingOverlay(QtWidgets.QWidget):
    """覆盖 host 内容区的读取遮罩。"""

    def __init__(self, host: QtWidgets.QTabWidget,
                 show_delay_ms: int = SHOW_DELAY_MS) -> None:
        super().__init__(host)
        self._host = host
        self.setObjectName("LoadingOverlay")
        self.setAutoFillBackground(True)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, True)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(24, 24, 24, 24)
        lay.setSpacing(14)
        lay.addStretch(1)

        self.spinner = SpinnerRing(size=42, parent=self)
        lay.addWidget(self.spinner, 0, QtCore.Qt.AlignmentFlag.AlignHCenter)

        self.lbl_title = QtWidgets.QLabel(TITLE, self)
        f = ui_font(TITLE_PT)
        f.setBold(True)
        self.lbl_title.setFont(f)
        self.lbl_title.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.lbl_title)

        self.bar = QtWidgets.QProgressBar(self)
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setTextVisible(True)
        self.bar.setFormat("%p%")
        pf = ui_font(PCT_PT)
        pf.setBold(True)
        self.bar.setFont(pf)
        self.bar.setFixedHeight(BAR_HEIGHT)
        self._apply_bar_width()
        lay.addWidget(self.bar, 0, QtCore.Qt.AlignmentFlag.AlignHCenter)

        self.lbl_phase = QtWidgets.QLabel("", self)
        self.lbl_phase.setFont(ui_font(PHASE_PT))
        self.lbl_phase.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.lbl_phase.setWordWrap(True)
        self.lbl_phase.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.lbl_phase)
        lay.addStretch(2)

        self.setMouseTracking(False)

        self._timer = QtCore.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(max(0, int(show_delay_ms)))
        self._timer.timeout.connect(self._reveal)
        self._active = False
        self._shown_by_timer = False

        host.installEventFilter(self)
        self.setGeometry(self._target_rect())
        self.hide()

    # ------------------------------------------------------------------ 对外
    def begin(self, name: str = "") -> None:
        self._active = True
        self._shown_by_timer = False
        self.bar.setValue(0)
        self.lbl_title.setText(TITLE)
        self.lbl_phase.setText(f"文件：{name}" if name else "")
        self._timer.start()

    def set_progress(self, fraction: float, message: str = "") -> None:
        if not self._active:
            return
        try:
            fr = float(fraction)
        except (TypeError, ValueError):
            return
        if not fr == fr:
            return
        pct = int(max(0.0, min(1.0, fr)) * 100 + 0.5)
        self.bar.setValue(pct)
        if message:
            self.lbl_phase.setText(str(message))
        if not self._timer.isActive() and not self.isVisible() and pct < 100:
            self._reveal()

    def finish(self, keep_pct: bool = True) -> None:
        if self._active and keep_pct:
            self.bar.setValue(100)

    def end(self) -> None:
        self._active = False
        self._shown_by_timer = False
        self._timer.stop()
        self.spinner.stop()
        self.hide()
        self.bar.setValue(0)
        self.lbl_phase.setText("")

    @property
    def active(self) -> bool:
        return self._active

    # ------------------------------------------------------------------ 内部
    def _reveal(self) -> None:
        if not self._active or self.isVisible():
            return
        self.setGeometry(self._target_rect())
        self.show()
        self.raise_()
        self.spinner.start()
        self._shown_by_timer = True

    def _target_rect(self) -> QtCore.QRect:
        r = self._host.rect()
        bar: Optional[QtCore.QRect] = None
        try:
            tb = self._host.tabBar()
            if tb is not None and tb.isVisible():
                bar = tb.geometry()
        except Exception:                            # pragma: no cover
            bar = None
        if bar is not None and bar.height() > 0 and bar.top() <= 2:
            top = bar.bottom() + 1
            return QtCore.QRect(0, top, r.width(), max(1, r.height() - top))
        return QtCore.QRect(r)

    def _apply_bar_width(self) -> None:
        bar = getattr(self, "bar", None)
        if bar is None:
            return
        w = self.width()
        if w <= 1:
            host = getattr(self, "_host", None)
            w = host.width() if host is not None else 0
        if w <= 1:
            return
        want = max(BAR_MIN_WIDTH, int(w * BAR_WIDTH_RATIO))
        want = min(want, max(120, w - BAR_EDGE_MARGIN * 2))
        bar.setFixedWidth(want)

    def resizeEvent(self, ev: QtGui.QResizeEvent) -> None:
        self._apply_bar_width()
        super().resizeEvent(ev)

    def eventFilter(self, obj: QtCore.QObject, ev: QtCore.QEvent) -> bool:
        if getattr(self, "_host", None) is not None and obj is self._host \
                and ev.type() in (QtCore.QEvent.Type.Resize, QtCore.QEvent.Type.Show):
            self.setGeometry(self._target_rect())
            self._apply_bar_width()
        return False

    def paintEvent(self, ev: QtGui.QPaintEvent) -> None:
        p = QtGui.QPainter(self)
        try:
            p.fillRect(self.rect(), self.palette().color(QtGui.QPalette.ColorRole.Window))
        finally:
            p.end()
        super().paintEvent(ev)
