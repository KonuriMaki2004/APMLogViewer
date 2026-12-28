# -*- coding: utf-8 -*-
"""apmlog.ui.theme —— 现代设计系统与主题引擎（跟随系统 / 浅色 / 深色 / 自定义 / 插件主题）。

分层设计：
* 统一由四色规格 ``(window, base, text, accent)`` 派生完整 Design Tokens，
  同时生成 QPalette 与精炼现代 QSS（圆角卡片、细滚动条、扁平表头、胶囊按钮、
  悬停高亮与聚焦描边），让暗色、浅色、自定义及第三方插件主题自动获得一致的现代质感；
* 刻意不在全局 QSS 里覆写 ``QToolTip`` 字号，保留 ``settings.install_tip_style`` 的
  QProxyStyle 提示字体控制；
* pyqtgraph 曲线配色按输入区底色亮度自动推导暗/亮调色板。
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

from PySide6 import QtCore, QtGui, QtWidgets

#: 界面主题取值。system 表示跟随操作系统深浅色。
UI_THEMES: tuple[str, ...] = ("system", "light", "dark", "custom")
UI_THEME_CN: dict[str, str] = {
    "system": "跟随系统",
    "light": "浅色",
    "dark": "深色",
    "custom": "自定义",
}

#: 自定义模式的四个颜色键（直接作为 settings 顶层键存）
CUSTOM_KEYS: tuple[str, ...] = ("c_window", "c_base", "c_text", "c_accent")
CUSTOM_LABELS: dict[str, str] = {
    "c_window": "控件底色",
    "c_base": "输入区底色",
    "c_text": "文字颜色",
    "c_accent": "强调色",
}
CUSTOM_HINTS: dict[str, str] = {
    "c_window": "窗口、工具条、表格底",
    "c_base": "列表、时间线、输入框底",
    "c_text": "正文文字",
    "c_accent": "选中行、游标、按钮高亮",
}

#: 现代航电工程配色：清爽高对比浅色 + 深空炭蓝暗色
BUILTIN: dict[str, dict[str, str]] = {
    "light": {"window": "#f2f5f9", "base": "#ffffff", "text": "#17202b", "accent": "#0284c7"},
    "dark": {"window": "#0f141b", "base": "#161e29", "text": "#e6edf3", "accent": "#38bdf8"},
}

#: 自定义的初值取浅色那套
CUSTOM_DEFAULTS: dict[str, str] = {
    "c_window": BUILTIN["light"]["window"],
    "c_base": BUILTIN["light"]["base"],
    "c_text": BUILTIN["light"]["text"],
    "c_accent": BUILTIN["light"]["accent"],
}

#: 出任何问题都回到这个内置主题（插件主题失效时的兜底）
DEFAULT_THEME = "system"

#: 插件主题在设置里的存法：``plugin:<插件 id>:<主题 id>``
PLUGIN_PREFIX = "plugin:"

#: 四色角色的别名（插件写 window 或 c_window 都认）
ROLE_ALIASES: dict[str, tuple[str, ...]] = {
    "window": ("window", "c_window"),
    "base": ("base", "c_base"),
    "text": ("text", "c_text"),
    "accent": ("accent", "c_accent"),
}


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def is_hex_color(value: Any) -> bool:
    """只接受 ``#rgb`` / ``#rrggbb`` 形式的字符串，别的都算脏数据。"""
    s = str(value or "").strip().lower()
    if not s.startswith("#") or len(s) not in (4, 7):
        return False
    try:
        int(s[1:], 16)
    except ValueError:
        return False
    return QtGui.QColor(s).isValid()


def normalize_hex(value: Any, fallback: str) -> str:
    return str(value).strip().lower() if is_hex_color(value) else fallback


def _qcolor(value: Any) -> QtGui.QColor:
    if isinstance(value, QtGui.QColor):
        return QtGui.QColor(value)
    return QtGui.QColor(str(value))


def luminance(color: Any) -> float:
    c = _qcolor(color)
    if not c.isValid():
        c = QtGui.QColor("#808080")
    c = c.toRgb()
    return (0.2126 * c.red() + 0.7152 * c.green() + 0.0722 * c.blue()) / 255.0


def _lin(v: float) -> float:
    return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4


def rel_luminance(color: Any) -> float:
    c = _qcolor(color).toRgb()
    if not c.isValid():
        c = QtGui.QColor("#808080").toRgb()
    return (0.2126 * _lin(c.red() / 255.0) + 0.7152 * _lin(c.green() / 255.0)
            + 0.0722 * _lin(c.blue() / 255.0))


def contrast(fg: Any, bg: Any) -> float:
    a, b = rel_luminance(fg), rel_luminance(bg)
    hi, lo = (a, b) if a >= b else (b, a)
    return (hi + 0.05) / (lo + 0.05)


def readable(fg: Any, bg: Any, min_ratio: float = 4.5) -> str:
    f, b = _qcolor(fg), _qcolor(bg)
    if not f.isValid() or not b.isValid():
        return str(fg)
    if contrast(f, b) >= min_ratio:
        return f.name()
    h, s, l, a = f.getHsl()
    up = contrast(QtGui.QColor.fromHsl(h, s, 255, a), b) >= contrast(QtGui.QColor.fromHsl(h, s, 0, a), b)
    step = 1 if up else -1
    cur = l
    for _ in range(256):
        cur += step
        if not 0 <= cur <= 255:
            break
        cand = QtGui.QColor.fromHsl(h, s, cur, a)
        if contrast(cand, b) >= min_ratio:
            return cand.name()
    return "#ffffff" if up else "#111318"


def bg_of(widget: Optional[QtWidgets.QWidget]) -> str:
    try:
        return widget.palette().color(QtGui.QPalette.ColorRole.Window).name()
    except Exception:                                # noqa: BLE001
        return "#ffffff"


def readable_on(widget: Optional[QtWidgets.QWidget], fg: Any, min_ratio: float = 4.5) -> str:
    return readable(fg, bg_of(widget), min_ratio)


def _mix(a: str, b: str, fa: float) -> str:
    """按权重 fa 从 a 朝 b 混合：fa=0 返回 a，fa=1 返回 b。"""
    ca, cb = QtGui.QColor(a).toRgb(), QtGui.QColor(b).toRgb()
    fb = 1.0 - fa
    return "#{:02x}{:02x}{:02x}".format(
        int(round(ca.red() * fb + cb.red() * fa)),
        int(round(ca.green() * fb + cb.green() * fa)),
        int(round(ca.blue() * fb + cb.blue() * fa)),
    )


def _rgba(hex_color: str, alpha: float) -> str:
    c = QtGui.QColor(hex_color).toRgb()
    a = max(0, min(255, int(round(alpha * 255))))
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {a})"


def system_scheme(app: Optional[QtWidgets.QApplication] = None) -> str:
    app = app or QtWidgets.QApplication.instance()
    try:
        cs = app.styleHints().colorScheme()
        if cs == QtCore.Qt.ColorScheme.Dark:
            return "dark"
        if cs == QtCore.Qt.ColorScheme.Light:
            return "light"
    except Exception:                                # noqa: BLE001
        pass
    try:
        return "dark" if luminance(app.palette().color(QtGui.QPalette.ColorRole.Window)) < 0.5 else "light"
    except Exception:                                # noqa: BLE001
        return "light"


# --------------------------------------------------------------------------- #
# 规格 → Design Tokens + QPalette + QSS
# --------------------------------------------------------------------------- #
def spec_for(mode: str, custom: Optional[Mapping[str, Any]] = None) -> dict[str, str]:
    m = str(mode or "system")
    if m in ("light", "dark"):
        return dict(BUILTIN[m])
    if m == "custom":
        src = custom or {}
        return {
            "window": normalize_hex(src.get("c_window"), CUSTOM_DEFAULTS["c_window"]),
            "base": normalize_hex(src.get("c_base"), CUSTOM_DEFAULTS["c_base"]),
            "text": normalize_hex(src.get("c_text"), CUSTOM_DEFAULTS["c_text"]),
            "accent": normalize_hex(src.get("c_accent"), CUSTOM_DEFAULTS["c_accent"]),
        }
    return dict(BUILTIN[system_scheme()])


def curve_for(spec: Mapping[str, str]) -> str:
    return "dark" if luminance(spec.get("base", "#ffffff")) < 0.5 else "light"


def tokens_for(spec: Mapping[str, str]) -> dict[str, Any]:
    """从四色规格派生完整现代 UI Design Tokens。"""
    win = str(spec.get("window", BUILTIN["light"]["window"]))
    base = str(spec.get("base", BUILTIN["light"]["base"]))
    text = str(spec.get("text", BUILTIN["light"]["text"]))
    accent = str(spec.get("accent", BUILTIN["light"]["accent"]))
    is_dark = luminance(win) < 0.5

    elevated = _mix(win, "#ffffff", 0.05) if is_dark else _mix(base, win, 0.15)
    card = _mix(base, "#ffffff", 0.04) if is_dark else base
    hover = _mix(card, "#ffffff", 0.08) if is_dark else _mix(card, text, 0.06)
    pressed = _mix(card, "#ffffff", 0.14) if is_dark else _mix(card, text, 0.11)
    border = _mix(win, "#ffffff", 0.13) if is_dark else _mix(win, text, 0.14)
    border_soft = _mix(win, "#ffffff", 0.08) if is_dark else _mix(win, text, 0.09)
    muted = _mix(text, win, 0.48)
    disabled = _mix(text, win, 0.62)
    alt = _mix(base, win, 0.38)
    on_accent = "#0a1016" if luminance(accent) > 0.56 else "#ffffff"
    accent_hover = _mix(accent, "#ffffff", 0.15) if is_dark else _mix(accent, "#000000", 0.12)
    accent_soft = _rgba(accent, 0.18 if is_dark else 0.14)
    scroll_thumb = _rgba(text, 0.24 if is_dark else 0.20)
    scroll_hover = _rgba(text, 0.42 if is_dark else 0.36)

    return {
        "is_dark": is_dark,
        "window": win,
        "base": base,
        "text": text,
        "accent": accent,
        "elevated": elevated,
        "card": card,
        "hover": hover,
        "pressed": pressed,
        "border": border,
        "border_soft": border_soft,
        "muted": muted,
        "disabled": disabled,
        "alt": alt,
        "on_accent": on_accent,
        "accent_hover": accent_hover,
        "accent_soft": accent_soft,
        "scroll_thumb": scroll_thumb,
        "scroll_hover": scroll_hover,
    }


def build_app_qss(spec: Mapping[str, str]) -> str:
    """生成现代统一 QSS（不覆盖 QToolTip 字号，保持与 QProxyStyle 兼容）。"""
    tk = tokens_for(spec)
    return f"""
QMainWindow, QDialog, QWidget#LoadingOverlay {{
    background-color: {tk['window']};
    color: {tk['text']};
}}
QToolBar#MainToolbar {{
    background-color: {tk['elevated']};
    border: none;
    border-bottom: 1px solid {tk['border']};
    padding: 4px 8px;
    spacing: 4px;
}}
QToolBar#MainToolbar::separator {{
    background-color: {tk['border_soft']};
    width: 1px;
    margin: 6px 4px;
}}
QToolBar#MainToolbar QToolButton {{
    background-color: transparent;
    color: {tk['text']};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 4px 9px;
}}
QToolBar#MainToolbar QToolButton:hover {{
    background-color: {tk['hover']};
    border-color: {tk['border_soft']};
}}
QToolBar#MainToolbar QToolButton:pressed {{
    background-color: {tk['pressed']};
}}
QToolBar#MainToolbar QToolButton:checked {{
    background-color: {tk['accent_soft']};
    border-color: {tk['accent']};
    color: {tk['accent']};
}}
QPushButton#NavPillButton {{
    background-color: transparent;
    border: none;
    border-radius: 7px;
    padding: 3px 12px;
    color: {tk['muted']};
}}
QPushButton#NavPillButton:hover {{
    color: {tk['text']};
}}
QPushButton#NavPillButton[active="true"] {{
    color: {tk['accent']};
}}
QWidget#SidebarCard {{
    background-color: {tk['elevated']};
    border-right: 1px solid {tk['border_soft']};
}}
QWidget#TimelineDock {{
    background-color: {tk['elevated']};
    border-top: 1px solid {tk['border']};
}}
QTabWidget#MainTabs::pane {{
    border: none;
    background-color: {tk['window']};
}}
QSplitter::handle {{
    background-color: {tk['border_soft']};
}}
QSplitter::handle:horizontal {{
    width: 2px;
}}
QSplitter::handle:vertical {{
    height: 2px;
}}
QSplitter::handle:hover {{
    background-color: {tk['accent']};
}}
QPushButton {{
    background-color: {tk['card']};
    color: {tk['text']};
    border: 1px solid {tk['border']};
    border-radius: 6px;
    padding: 4px 11px;
}}
QPushButton:hover {{
    background-color: {tk['hover']};
    border-color: {tk['accent']};
}}
QPushButton:pressed {{
    background-color: {tk['pressed']};
}}
QPushButton:checked {{
    background-color: {tk['accent']};
    border-color: {tk['accent']};
    color: {tk['on_accent']};
    font-weight: 600;
}}
QPushButton:disabled {{
    color: {tk['disabled']};
    background-color: {tk['window']};
    border-color: {tk['border_soft']};
}}
QPushButton[role="primary"] {{
    background-color: {tk['accent']};
    color: {tk['on_accent']};
    border: 1px solid {tk['accent']};
    font-weight: 600;
}}
QPushButton[role="primary"]:hover {{
    background-color: {tk['accent_hover']};
    border-color: {tk['accent_hover']};
}}
QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background-color: {tk['base']};
    color: {tk['text']};
    border: 1px solid {tk['border']};
    border-radius: 6px;
    padding: 4px 8px;
    selection-background-color: {tk['accent']};
    selection-color: {tk['on_accent']};
}}
QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{
    border-color: {tk['accent']};
}}
QComboBox::drop-down {{
    border: none;
    width: 20px;
}}
QComboBox QAbstractItemView {{
    background-color: {tk['card']};
    color: {tk['text']};
    border: 1px solid {tk['border']};
    border-radius: 6px;
    selection-background-color: {tk['accent_soft']};
    selection-color: {tk['text']};
    outline: 0;
}}
QListWidget, QTreeWidget, QTableWidget, QTableView {{
    background-color: {tk['base']};
    alternate-background-color: {tk['alt']};
    color: {tk['text']};
    border: 1px solid {tk['border_soft']};
    border-radius: 7px;
    gridline-color: {tk['border_soft']};
    outline: 0;
}}
QListWidget::item, QTreeWidget::item {{
    padding: 3px 6px;
    border-radius: 4px;
}}
QListWidget::item:hover, QTreeWidget::item:hover {{
    background-color: {tk['hover']};
}}
QListWidget::item:selected, QTreeWidget::item:selected,
QTableWidget::item:selected, QTableView::item:selected {{
    background-color: {tk['accent_soft']};
    color: {tk['text']};
}}
QHeaderView::section {{
    background-color: {tk['elevated']};
    color: {tk['muted']};
    border: none;
    border-bottom: 1px solid {tk['border']};
    border-right: 1px solid {tk['border_soft']};
    padding: 5px 8px;
    font-weight: 600;
}}
QGroupBox {{
    border: 1px solid {tk['border']};
    border-radius: 8px;
    margin-top: 10px;
    padding-top: 8px;
    background-color: {tk['elevated']};
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 6px;
    color: {tk['muted']};
    font-weight: 600;
}}
QProgressBar {{
    background-color: {tk['base']};
    border: 1px solid {tk['border']};
    border-radius: 8px;
    text-align: center;
    color: {tk['text']};
}}
QProgressBar::chunk {{
    background-color: {tk['accent']};
    border-radius: 7px;
}}
QCheckBox {{
    spacing: 6px;
    color: {tk['text']};
}}
QCheckBox::indicator {{
    width: 15px;
    height: 15px;
    border-radius: 4px;
    border: 1px solid {tk['border']};
    background-color: {tk['base']};
}}
QCheckBox::indicator:hover {{
    border-color: {tk['accent']};
}}
QCheckBox::indicator:checked {{
    background-color: {tk['accent']};
    border-color: {tk['accent']};
}}
QStatusBar {{
    background-color: {tk['elevated']};
    color: {tk['muted']};
    border-top: 1px solid {tk['border_soft']};
    padding: 2px 8px;
}}
QStatusBar::item {{
    border: none;
}}
QMenu {{
    background-color: {tk['card']};
    color: {tk['text']};
    border: 1px solid {tk['border']};
    border-radius: 8px;
    padding: 4px;
}}
QMenu::item {{
    padding: 5px 20px 5px 12px;
    border-radius: 5px;
}}
QMenu::item:selected {{
    background-color: {tk['accent_soft']};
    color: {tk['text']};
}}
QMenu::separator {{
    height: 1px;
    background: {tk['border_soft']};
    margin: 4px 8px;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 8px;
    margin: 2px 1px 2px 1px;
}}
QScrollBar::handle:vertical {{
    background: {tk['scroll_thumb']};
    min-height: 28px;
    border-radius: 4px;
}}
QScrollBar::handle:vertical:hover {{
    background: {tk['scroll_hover']};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: none;
    height: 0px;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 8px;
    margin: 1px 2px 1px 2px;
}}
QScrollBar::handle:horizontal {{
    background: {tk['scroll_thumb']};
    min-width: 28px;
    border-radius: 4px;
}}
QScrollBar::handle:horizontal:hover {{
    background: {tk['scroll_hover']};
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: none;
    width: 0px;
}}
"""


# --------------------------------------------------------------------------- #
# 插件主题（外部插件提供的四色主题）
# --------------------------------------------------------------------------- #
def theme_value(plugin_id: str, theme_id: str) -> str:
    return f"{PLUGIN_PREFIX}{plugin_id}:{theme_id}"


def is_plugin_theme(value: Any) -> bool:
    return str(value or "").startswith(PLUGIN_PREFIX)


def parse_plugin_theme(value: Any) -> Optional[tuple[str, str]]:
    s = str(value or "")
    if not s.startswith(PLUGIN_PREFIX):
        return None
    pid, sep, tid = s[len(PLUGIN_PREFIX):].partition(":")
    if not (sep and pid and tid):
        return None
    return pid, tid


def spec_from_theme(theme: Any) -> dict[str, str]:
    colors = theme.get("colors") if isinstance(theme, Mapping) else getattr(theme, "colors", None)
    if not isinstance(colors, Mapping):
        raise ValueError("主题必须给出 colors（window/base/text/accent 四色）")
    out: dict[str, str] = {}
    missing: list[str] = []
    for role, names in ROLE_ALIASES.items():
        raw = None
        for n in names:
            if n in colors:
                raw = colors[n]
                break
        if not is_hex_color(raw):
            missing.append(role)
            continue
        out[role] = str(raw).strip().lower()
    if missing:
        raise ValueError("主题颜色缺失或非法：" + "、".join(missing))
    return out


def _apply_palette_and_style(app: QtWidgets.QApplication, spec: Mapping[str, str]) -> None:
    """只把调色板刷到 QApplication（不装全局 QSS，避免 Qt 用 QStyleSheetStyle 包住
    _TipStyle 代理或清掉独立控件的 autoFillBackground）；现代 QSS 由主窗按需通过
    :func:`apply_window_qss` 施加。"""
    app.setPalette(palette_for(spec))


def apply_window_qss(window: Optional[QtWidgets.QWidget], spec: Mapping[str, str]) -> None:
    """把现代设计系统 QSS 应用到主窗/顶层对话框，不影响 QApplication 级样式代理。"""
    if window is None:
        return
    try:
        window.setStyleSheet(build_app_qss(spec))
    except Exception:  # noqa: BLE001
        pass


def apply_spec(app: Optional[QtWidgets.QApplication], spec: Mapping[str, str],
               curve: str = "") -> str:
    if app is None:
        return curve if curve in ("light", "dark") else "light"
    _apply_palette_and_style(app, spec)
    return curve if curve in ("light", "dark") else curve_for(spec)


def palette_for(spec: Mapping[str, str]) -> QtGui.QPalette:
    win = str(spec.get("window", BUILTIN["light"]["window"]))
    base = str(spec.get("base", BUILTIN["light"]["base"]))
    text = str(spec.get("text", BUILTIN["light"]["text"]))
    accent = str(spec.get("accent", BUILTIN["light"]["accent"]))

    pal = QtGui.QPalette()
    on_accent = "#0a1016" if luminance(accent) > 0.56 else "#ffffff"
    disabled = _mix(text, win, 0.55)
    placeholder = _mix(text, base, 0.62)
    alternate = _mix(base, win, 0.42)
    tip_bg = _mix(base, "#ffffe1", 0.08)

    roles_active: list[tuple[QtGui.QPalette.ColorRole, str]] = [
        (QtGui.QPalette.ColorRole.Window, win),
        (QtGui.QPalette.ColorRole.WindowText, text),
        (QtGui.QPalette.ColorRole.Base, base),
        (QtGui.QPalette.ColorRole.AlternateBase, alternate),
        (QtGui.QPalette.ColorRole.Text, text),
        (QtGui.QPalette.ColorRole.Button, win),
        (QtGui.QPalette.ColorRole.ButtonText, text),
        (QtGui.QPalette.ColorRole.ToolTipBase, tip_bg),
        (QtGui.QPalette.ColorRole.ToolTipText, text),
        (QtGui.QPalette.ColorRole.PlaceholderText, placeholder),
        (QtGui.QPalette.ColorRole.Link, accent),
        (QtGui.QPalette.ColorRole.Highlight, accent),
        (QtGui.QPalette.ColorRole.HighlightedText, on_accent),
    ]
    groups = (QtGui.QPalette.ColorGroup.Active, QtGui.QPalette.ColorGroup.Inactive)
    for grp in groups:
        for role, col in roles_active:
            pal.setColor(grp, role, QtGui.QColor(col))
    for role, col in roles_active:
        if role in (QtGui.QPalette.ColorRole.Highlight, QtGui.QPalette.ColorRole.HighlightedText,
                    QtGui.QPalette.ColorRole.Window, QtGui.QPalette.ColorRole.Base,
                    QtGui.QPalette.ColorRole.AlternateBase, QtGui.QPalette.ColorRole.ToolTipBase,
                    QtGui.QPalette.ColorRole.Link):
            pal.setColor(QtGui.QPalette.ColorGroup.Disabled, role, QtGui.QColor(col))
        else:
            pal.setColor(QtGui.QPalette.ColorGroup.Disabled, role, QtGui.QColor(disabled))
    return pal


def apply(app: Optional[QtWidgets.QApplication], mode: str,
          custom: Optional[Mapping[str, Any]] = None) -> str:
    if app is None:
        return "light"
    spec = spec_for(mode, custom)
    _apply_palette_and_style(app, spec)
    return curve_for(spec)


def apply_settings(app: Optional[QtWidgets.QApplication] = None,
                   settings_obj: Any = None) -> str:
    if settings_obj is None:
        from apmlog.ui.settings import settings as _s
        settings_obj = _s()
    app = app or QtWidgets.QApplication.instance()
    custom = {k: settings_obj.get(k) for k in CUSTOM_KEYS}
    return apply(app, str(settings_obj.get("ui_theme")), custom)
