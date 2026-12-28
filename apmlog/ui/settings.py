# -*- coding: utf-8 -*-
"""apmlog.ui.settings —— 工具级设置：悬浮提示、曲线外观、下载块数、缓存。

存在 ``%LOCALAPPDATA%\\APMLogViewer\\settings.json``（与视图记忆 views.json 同目录），
**绝不写进用户的日志目录**。改一项就落盘并发 ``changed`` 信号，界面立刻生效，不用重启。

悬浮提示的留存时间是这里的核心：Qt 的 ``QToolTip`` 默认在鼠标静止一小会儿后自己
消失，事件徽标那种多行提示根本来不及读完。Qt 6.12 已经把被动提示的过期 hint
（``SH_ToolTip_ExpireTimeout``）删掉了，留存时间**只能**由 :func:`show_tip` 传给
``QToolTip.showText`` 的 ``msec`` 形参控制；:class:`_TipStyle` 只负责把“出现前延迟”
（``SH_ToolTip_WakeUpDelay``）也接到设置上，让按钮、表格那种被动 ``setToolTip`` 同步。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from PySide6 import QtCore, QtGui, QtWidgets

from apmlog.core import cache as _cache
from apmlog.core import reader as _rd
from apmlog.ui import modecolors as _mc        # 时间线模式色带配色（纯函数，无 Qt 依赖）
from apmlog.ui import modecolors as _modecolors
from apmlog.ui import theme                    # 界面主题（theme 只在函数里反向引用 settings）

try:                                            # 机型清单的唯一真源（settings 只做合法性校验）
    from apmlog.ui.model3d import MODEL_CHOICES as _MAP3D_CHOICES_LIST
    from apmlog.ui.model3d import MODEL_ORDER as _MAP3D_MODEL_IDS
except Exception:                               # pragma: no cover - 极端裁剪环境兜底
    _MAP3D_MODEL_IDS = ("quad_x", "quad_h", "quad_plus", "hexa_x", "octa_x",
                        "plane", "vtol", "arrow")
    _MAP3D_CHOICES_LIST = tuple((m, m) for m in _MAP3D_MODEL_IDS)

log = logging.getLogger(__name__)

#: ``QToolTip.showText`` 的 msec 没有“无限”取值，1 小时等价“直到移开鼠标”
TIP_FOREVER_MS = 3_600_000

#: 设置项默认值（也是“恢复默认”的目标）
DEFAULTS: dict[str, Any] = {
    "tip_seconds": 0,          # 0 = 不自动消失（移开鼠标才关）
    "tip_delay_ms": 400,       # 提示出现前的延迟
    "tip_font_pt": 0,          # 0 = 跟随应用字体
    "lane_min_h": 132,         # 每条泳道最小像元高
    "ui_theme": "system",      # 界面主题 system|light|dark|custom
    "c_window": theme.CUSTOM_DEFAULTS["c_window"],   # 自定义：控件/窗口底色
    "c_base": theme.CUSTOM_DEFAULTS["c_base"],       # 自定义：输入区与时间线底色
    "c_text": theme.CUSTOM_DEFAULTS["c_text"],       # 自定义：正文文字
    "c_accent": theme.CUSTOM_DEFAULTS["c_accent"],   # 自定义：选中与游标强调色
    "theme": "light",          # 曲线主题 light|dark
    "badge_tol_px": 9.0,       # 事件徽标悬停命中容差
    "refine_debounce_ms": 350,  # 滚轮放大后回内核重取数的去抖
    "dl_blocks": 120,          # 飞控下载每请求块数（真机扫参最优）
    "dl_transport": "auto",    # 下载通道：auto（MAVFTP→回退 LOG_*）/ ftp / log
    "play_rate": 4.0,          # 时间线播放倍速（日志是真实时间，4× 十分钟飞行 2.5 分播完）
    "play_follow": False,      # 播放时地图视野是否跟着飞机走
    "gauge_show": True,        # 地图左下角的罗盘/姿态球仪表
    # 告警阈值：界面上直接改，覆盖 config/alerts.yaml 里的同名项（改完立即重算）
    "vibe_warn": 30.0,         # 振动警告阈值 m/s²（1s 窗内任一轴峰值）
    "vibe_crit": 60.0,         # 振动严重阈值 m/s²
    # 电池阈值：默认按单芯电压判定（3.3V 警告 / 3.1V 严重），整包阈值 0 = 不启用
    # cell_count = 电芯数（几 S），0 = 自动识别；界面上手填的优先于自动识别
    "cell_count": 0,           # 电芯数（0=自动，例如 14 表示 14S）
    "cell_warn": 3.3,          # 单芯电压低于此值 → 警告（V/芯）
    "cell_crit": 3.1,          # 单芯电压低于此值 → 严重（V/芯）
    "pack_warn_v": 0.0,        # 整包欠压警告（V，0 = 不启用）
    "pack_crit_v": 0.0,        # 整包欠压严重（V，0 = 不启用）
    # 左侧日志列表默认只列能打开的 .BIN。一个真实日志目录里 .rlog/.tlog 往往比
    # .BIN 多十几倍（实测 1461 个里只有 106 个可打开），全列出来就是刷屏。
    "list_only_bin": True,
    # 时间线飞行模式色带的**覆盖层**：只记用户改过的模式 {"LOITER":"#rrggbb"}。
    # 存字符串而不是 dict：设置项一律标量，避免 DEFAULTS 里的可变对象被就地修改。
    "mode_colors": "{}",
    # 插件额外扫描目录（JSON 数组字符串）。默认目录永远是
    # %LOCALAPPDATA%\APMLogViewer\plugins，这里只记用户自己追加的。
    "plugin_dirs": "[]",
    # 解析缓存自动清理：开关 + 策略（7d / 3d / 1g / custom）+ 自定义条件
    "cache_auto_clean": False,
    "cache_clean_policy": "7d",
    "cache_custom_days": 7,     # 自定义：超过 N 天未使用就删（0 = 不限）
    "cache_custom_mb": 1024,    # 自定义：占用超过 N MB 就删到阀值以下（0 = 不限）
    "cache_clean_last_ts": 0.0,  # 上次自动清理时间（Unix 秒，0 = 从未）
    "cache_clean_last_freed": 0,  # 上次释放字节数（只用于界面显示）
    # ---- 3D 地图（轨迹地图页）：全部新前缀 map3d_*，不碰已退役的 gauge_3d ----
    "map3d_default_view": "2d",      # 打开日志时：2d / 3d / last（记住上次）
    "map3d_last_view": "2d",         # “记住上次”实际用的值
    "map3d_model": "auto",           # auto 或 model3d.MODELS 的 id
    "map3d_model_scale": 1.0,        # 机体模型缩放倍率
    "map3d_color": "track",          # track / alt / speed
    "map3d_camera": "orbit",         # orbit / follow / chase
    "map3d_drop_lines": True,        # 高度垂线（Drop lines）
    "map3d_body_axes": True,         # 机体三轴
    "map3d_speed_vector": False,     # 速度矢量
    "map3d_rfnd_profile": True,      # RFND 雷达真实地面剖面（阶段 2）
    "map3d_terrain": False,          # DEM 真实地形（阶段 2）
    "map3d_terrain_anchor": True,    # 起飞点贴地锚定（阶段 2）
    "map3d_terrain_exag": 1.0,       # 地形夸张倍率（阶段 2）
    "map3d_z_offset": 0.0,           # Z 偏移微调，米（阶段 2）
    "map3d_dem_url": ("https://s3.amazonaws.com/elevation-tiles-prod/"
                      "terrarium/{z}/{x}/{y}.png"),
    # P1/P2 新增：尺寸模式 / 垂线间距 / 帘幕 / 彗尾 / 航点
    "map3d_model_size_mode": "fixed_px",
    "map3d_drop_spacing_m": 8.0,
    "map3d_curtain": False,
    "map3d_trail_mode": False,
    "map3d_trail_sec": 15.0,
    "map3d_show_waypoints": True,
}

#: 取值范围，越界一律夹住而不是报错
RANGES: dict[str, tuple[float, float]] = {
    "tip_seconds": (0, 3600),
    "tip_delay_ms": (0, 3000),
    "tip_font_pt": (0, 28),
    "lane_min_h": (70, 400),
    "theme": (0, 0),
    "badge_tol_px": (2.0, 40.0),
    "refine_debounce_ms": (0, 3000),
    "vibe_warn": (1.0, 200.0),
    "vibe_crit": (1.0, 200.0),
    "cell_count": (0.0, 24.0),
    "cell_warn": (0.0, 60.0),
    "cell_crit": (0.0, 60.0),
    "pack_warn_v": (0.0, 200.0),
    "pack_crit_v": (0.0, 200.0),
    "dl_blocks": (1, 160),
    "play_rate": (0.25, 64.0),
    "cache_custom_days": (0, 365),
    "cache_custom_mb": (0, 1024 * 1024),
    "cache_clean_last_ts": (0.0, 1e11),
    "cache_clean_last_freed": (0, 1 << 44),
    "map3d_model_scale": (0.2, 5.0),
    "map3d_terrain_exag": (1.0, 5.0),
    "map3d_z_offset": (-50.0, 50.0),
    "map3d_drop_spacing_m": (2.0, 50.0),
    "map3d_trail_sec": (2.0, 120.0),
}

#: 已经做掉的功能留下的旧键。未知键本来会被 `_raw_extras` 原样存回去（为了前向
#: 兼容），所以退役键必须在这里列一次，否则它永远烂在用户的 settings.json 里。
#: gauge_3d：3D 模型预览经讨论取消，连开关一起删了。
RETIRED_KEYS: tuple[str, ...] = ("gauge_3d",)

THEMES = ("light", "dark")
THEME_CN = {"light": "浅色", "dark": "深色"}


def settings_path() -> Path:
    """``%LOCALAPPDATA%\\APMLogViewer\\settings.json``（APMLOG_CACHE 优先时跟着走）。"""
    return _rd.cache_root().parent / "settings.json"


def _clean(key: str, value: Any) -> Any:
    """按默认值的类型收敛，并把数字夹进 RANGES。"""
    dflt = DEFAULTS.get(key)
    if key == "theme":
        s = str(value or "")
        return s if s in THEMES else str(dflt)
    if key == "ui_theme":
        s = str(value or "")
        # 插件主题写成 plugin:<pid>:<id>：语法对就收，**存不存在由应用时杏认**
        # （插件可能还没加载，或者已经卸了；那种情况由主窗回退默认主题）。
        if s in theme.UI_THEMES or theme.is_plugin_theme(s):
            return s
        return str(dflt)
    if key in theme.CUSTOM_KEYS:
        return theme.normalize_hex(value, str(dflt))
    if key == "map3d_default_view":
        s = str(value or "")
        return s if s in ("2d", "3d", "last") else str(dflt)
    if key == "map3d_last_view":
        s = str(value or "")
        return s if s in ("2d", "3d") else str(dflt)
    if key == "map3d_model":
        s = str(value or "auto")
        return s if s == "auto" or s in _MAP3D_MODEL_IDS else str(dflt)
    if key == "map3d_color":
        s = str(value or "")
        return s if s in ("track", "alt", "speed", "mode", "climb", "vibe",
                          "batt") else str(dflt)
    if key == "map3d_model_size_mode":
        s = str(value or "")
        return s if s in ("fixed_px", "boost", "real") else str(dflt)
    if key == "map3d_camera":
        s = str(value or "")
        return s if s in ("orbit", "follow", "chase") else str(dflt)
    if key == "map3d_dem_url":
        s = str(value or "").strip()
        return (s[:500] if s else str(dflt))
    try:
        if isinstance(dflt, bool):
            return bool(value)
        if isinstance(dflt, int):
            lo, hi = RANGES[key]
            return int(min(max(int(round(float(value))), int(lo)), int(hi)))
        if isinstance(dflt, float):
            lo, hi = RANGES[key]
            return float(min(max(float(value), lo), hi))
    except (TypeError, ValueError):
        return dflt
    return value


class Settings(QtCore.QObject):
    """一个进程内的设置仓库；``changed(key, value)`` 让界面即时跟随。"""

    changed = QtCore.Signal(str, object)

    _instance: Optional["Settings"] = None

    def __init__(self, path: Optional[Path] = None, parent: Optional[QtCore.QObject] = None) -> None:
        super().__init__(parent)
        self._path = Path(path) if path is not None else settings_path()
        self._data: dict[str, Any] = dict(DEFAULTS)
        self.load()

    # -- 单例
    @classmethod
    def instance(cls) -> "Settings":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def set_instance(cls, s: Optional["Settings"]) -> None:
        cls._instance = s

    # -- 读写
    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> None:
        data: dict[str, Any] = dict(DEFAULTS)
        dropped = False
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                dropped = any(k in raw for k in RETIRED_KEYS)
                for k, v in raw.items():
                    if k in RETIRED_KEYS:
                        continue                                            # 已退役，不再回写
                    data[k] = _clean(k, v) if k in DEFAULTS else v   # 未知键原样留着，前向兼容
                self._raw_extras = {k: v for k, v in raw.items()
                                    if k not in DEFAULTS and k not in RETIRED_KEYS}
            else:
                self._raw_extras = {}
        except FileNotFoundError:
            self._raw_extras = {}
        except Exception as exc:                                        # noqa: BLE001
            log.warning("设置文件读不了（%s），本次用默认值：%s", self._path, exc)
            self._raw_extras = {}
        self._data = data
        if dropped:
            self.save()          # 发过现旧键就顺手洗一次文件，不靠下次写盘碰运气

    def save(self) -> bool:
        """临时文件 + os.replace，避免 GUI 与批量进程同时写时留下半截 JSON。"""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            out = dict(self._data)
            out.update(getattr(self, "_raw_extras", {}))
            tmp = self._path.with_name(self._path.name + f".tmp{os.getpid()}")
            tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
            with tmp.open("rb+") as fh:
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
            return True
        except Exception as exc:                                        # noqa: BLE001
            log.warning("设置保存失败 %s: %s", self._path, exc)
            return False

    def as_dict(self) -> dict[str, Any]:
        return dict(self._data)

    def get(self, key: str) -> Any:
        return self._data.get(key, DEFAULTS.get(key))

    def set(self, key: str, value: Any, save: bool = True) -> Any:
        v = _clean(key, value)
        if self._data.get(key) == v:
            return v                                    # 同值不发信号，避免控件回环
        self._data[key] = v
        if save:
            self.save()
        self.changed.emit(key, v)
        return v

    # ---- 模式色带配色（覆盖层：没改过的模式仍用难度阶梯默认值）
    def mode_color_overrides(self) -> dict[str, str]:
        return _mc.parse_overrides(self.get("mode_colors"))

    def mode_color(self, name: str) -> str:
        """某模式当前颜色（用户覆盖优先，否则难度阶梯默认）。"""
        return _mc.resolve(name, self.mode_color_overrides())

    def set_mode_color(self, name: str, hex_color: str) -> str:
        """改一个模式的颜色；其它模式与分段划分不受影响。返回最终颜色。"""
        nm = str(name or "").strip().upper()
        norm = _mc.normalize_hex(hex_color)
        if not nm or norm is None:
            return self.mode_color(nm)
        ov = self.mode_color_overrides()
        ov[nm] = norm
        self.set("mode_colors", _mc.dump_overrides(ov))
        return norm

    def clear_mode_color(self, name: str) -> None:
        """把单个模式恢复成默认色。"""
        ov = self.mode_color_overrides()
        if ov.pop(str(name or "").strip().upper(), None) is not None:
            self.set("mode_colors", _mc.dump_overrides(ov))

    def reset_mode_colors(self) -> None:
        """恢复默认：清空覆盖层，全部回到难度阶梯配色。"""
        self.set("mode_colors", "{}")

    def mode_color_palette(self, modes: Iterable[str] = ()) -> dict[str, str]:
        return _mc.palette(self.mode_color_overrides(), modes)

    def reset(self) -> None:
        for k in DEFAULTS:
            self.set(k, DEFAULTS[k])

    # -- 派生值
    def tip_msec(self) -> int:
        """程序化 QToolTip 的留存毫秒；0 秒 → 1 小时（等价“移开才关”）。"""
        sec = float(self.get("tip_seconds") or 0)
        return TIP_FOREVER_MS if sec <= 0 else int(max(200, round(sec * 1000)))

    def tip_expire_ms(self) -> int:
        """兼容旧名：程序化提示的留存毫秒（Qt 6 已无被动提示过期 hint）。"""
        return self.tip_msec()

    def tip_wake_ms(self) -> int:
        return int(max(0, min(3000, int(self.get("tip_delay_ms") or 0))))


def settings() -> Settings:
    return Settings.instance()


# --------------------------------------------------------------------------- #
# 悬浮提示统一入口
# --------------------------------------------------------------------------- #

def show_tip(widget: Optional[QtWidgets.QWidget], text: str,
             pos: Optional[QtCore.QPoint] = None) -> None:
    """发一条悬浮提示，留存时间取设置。

    Qt 6 已经取消了“被动提示过期时间”的 style hint，鼠标静止后提示自己消失的时长
    只能由这里的 ``msec`` 形参控制：传大值就是“不自动消失，移开才关”。
    ``QToolTip`` 在 ``QtWidgets`` 不在 ``QtGui``（PySide6 6.12 实测），写错会让每次
    鼠标移动都抛 ``AttributeError``。
    """
    if not text:
        return
    p = pos if pos is not None else QtGui.QCursor.pos()
    try:
        QtWidgets.QToolTip.showText(p, text, widget, QtCore.QRect(), settings().tip_msec())
    except TypeError:                                   # pragma: no cover - 老绑定无 msec 形参
        QtWidgets.QToolTip.showText(p, text, widget)


def hide_tip() -> None:
    if QtWidgets.QToolTip.isVisible():
        QtWidgets.QToolTip.hideText()


def apply_tip_font(app: Optional[QtWidgets.QApplication], pt: Optional[float] = None) -> bool:
    """只改 TipLabel 这一类控件的字号，不动全局字体；pt<=0 恢复跟随应用字体。"""
    if app is None:
        return False
    size = int(round(float(pt if pt is not None else settings().get("tip_font_pt")) or 0))
    f = QtGui.QFont(app.font("TipLabel"))
    if size <= 0:
        f = QtGui.QFont(app.font())
    else:
        f.setPointSize(size)
    app.setFont(f, "TipLabel")
    return True


#: Qt 6.12 实测：StyleHint 里只剩 WakeUpDelay / FallAsleepDelay，
#: **SH_ToolTip_ExpireTimeout 已被删掉**，所以“留存多久”只能靠 showText 的 msec。
_WAKEUP_HINT = int(QtWidgets.QStyle.StyleHint.SH_ToolTip_WakeUpDelay)


class _TipStyle(QtWidgets.QProxyStyle):
    """把设置里的“提示出现前延迟”应用到被动 tooltip（按钮、表格行那种）。"""

    def styleHint(self, hint: Any, option: Any = None, widget: Any = None,
                  extra: Any = None) -> Any:                                   # noqa: N802
        try:
            if int(hint) == _WAKEUP_HINT:
                return settings().tip_wake_ms()
        except Exception:                                                      # noqa: BLE001
            # 这里招异常会让整个窗口控件构造失败（SystemError: returned NULL），必须兑住
            log.debug("tooltip styleHint 异常，退回默认", exc_info=True)
        return super().styleHint(hint, option, widget, extra)


def install_tip_style(app: QtWidgets.QApplication, base_style: str = "Fusion") -> bool:
    """装上样式代理。必须在建任何窗口之前调用一次。

    注意 ``QApplication.setStyle()`` 会接管并删掉旧 style，所以代理不能包住当前
    style 实例（会变悬空指针），用无参构造让代理自己建一个基风格；同时留一份
    Python 引用防止包装器被回收。
    """
    try:
        # 基风格用名字而不是实例：setStyle 会删旧 style，包住当前实例会变悬空指针。
        # 选 Fusion 而不是 Windows 默认的 windowsvista：后者画工具条/标签页走系统
        # UxTheme，不听我们设的 palette，浅色主题下就会出现“浅底白字”。
        keys = [k.lower() for k in QtWidgets.QStyleFactory.keys()]
        style = _TipStyle(base_style) if base_style.lower() in keys else _TipStyle()
        app.setStyle(style)
        app._apmlog_tip_style = style
        cur = app.style()
        if isinstance(cur, _TipStyle):
            return True
        # 全局 QSS 开启时 Qt 会用 QStyleSheetStyle 包住外层，底层的 baseStyle 仍是 _TipStyle
        base_fn = getattr(cur, "baseStyle", None)
        if callable(base_fn) and isinstance(base_fn(), _TipStyle):
            return True
        return cur.styleHint(QtWidgets.QStyle.StyleHint.SH_ToolTip_WakeUpDelay) == settings().tip_wake_ms()
    except Exception as exc:                                                    # noqa: BLE001
        log.warning("tooltip 样式代理安装失败：%s", exc)
        return False


# --------------------------------------------------------------------------- #
# 缓存维护
# --------------------------------------------------------------------------- #

def cache_dir() -> Path:
    return _rd.cache_root()


def cache_usage_text(root: Optional[Path] = None) -> str:
    """当前缓存占用的可读文字（失败也返回非空）。

    设置页与状态栏都用它，保证“没缓存”与“算不出来”不会都显示成空白。
    """
    root = cache_dir() if root is None else Path(root)
    try:
        usage = _cache.scan(root)
        total = usage.bytes
    except Exception:                                     # noqa: BLE001
        total = 0
    try:
        from apmlog.core.model import human_size
        size = human_size(float(total))
    except Exception:                                     # noqa: BLE001
        size = f"{total} B"
    return size


class CacheJanitor(QtCore.QObject):
    """后台跑一次“按策略清理”，完成后发 ``done(dict)``。

    放到线程里是因为要扫目录并删文件，几百 MB 时同步做会卡住主窗。
    """

    done = QtCore.Signal(dict)

    def __init__(self, parent: Optional[QtCore.QObject] = None) -> None:
        super().__init__(parent)
        self._busy = False

    def busy(self) -> bool:
        return self._busy

    def run_async(self, *, force: bool = False) -> bool:
        """发起一次清理；已有任务在跑就返回 False。"""
        if self._busy:
            return False
        self._busy = True
        root = cache_dir()
        settings = Settings.instance()
        threading.Thread(target=self._work, args=(root, settings, force),
                         name="cache-janitor", daemon=True).start()
        return True

    def _work(self, root: Path, settings: "Settings", force: bool) -> None:
        res: dict = {}
        try:
            res = _cache.run_if_due(root, settings, force=force) or {}
        except Exception:                                 # noqa: BLE001 线程里不招异常
            log.exception("缓存自动清理失败")
            res = {"error": "清理失败，详见日志"}
        finally:
            self._busy = False
        try:
            self.done.emit(res)
        except RuntimeError:                              # 接收方已销毁
            pass


def clear_parse_cache(keep_last: int = 0) -> tuple[int, int]:
    """删掉解析缓存目录里的 npz/json（日志重解析即可重建），返回 (删除文件数, 释放字节)。

    只动 ``cache/`` 里面的东西：``settings.json`` / ``views.json`` / ``link.json``
    在同级的 ``APMLogViewer/``，不在本函数作用范围内。
    """
    root = cache_dir()
    n = b = 0
    if not root.exists():
        return (0, 0)
    entries = sorted((p for p in root.iterdir() if p.is_dir()),
                     key=lambda p: p.stat().st_mtime, reverse=True)
    for d in entries[keep_last:]:
        for f in d.rglob("*"):
            try:
                if f.is_file():
                    b += int(f.stat().st_size)
                    n += 1
            except OSError:
                continue
        shutil.rmtree(d, ignore_errors=True)
    return (n, b)


def open_in_explorer(path: Path) -> bool:
    """在系统文件管理器里打开目录（Windows 资源管理器 / xdg-open / open）。"""
    try:
        path.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(path))                      # type: ignore[attr-defined]
        else:
            QtCore.QProcess.startDetached("xdg-open" if sys.platform != "darwin" else "open",
                                          [str(path)])
        return True
    except Exception as exc:                              # noqa: BLE001
        log.warning("打不开目录 %s: %s", path, exc)
        return False


# --------------------------------------------------------------------------- #
# 设置对话框
# --------------------------------------------------------------------------- #

_MIN_W = 1040          # 设置页观感最小宽（常规页左右两列各约 500）
_MIN_H = 680           # 设置页观感最小高（不强行撑破 1080p/小屏可用区）


class SettingsDialog(QtWidgets.QDialog):
    """常用设置都在这；改一项立即落盘并生效，不需要重启。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None,
                 s: Optional[Settings] = None,
                 cells_provider: Optional[Callable[[], dict]] = None,
                 themes_provider: Optional[Callable[[], list]] = None,
                 janitor: Optional["CacheJanitor"] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("设置")
        self.s = s or Settings.instance()
        # 由主窗口提供“当前日志自动识别出的电芯数”，对话框自己拿不到 store
        self._cells_provider = cells_provider
        # 插件主题清单也由主窗给（对话框不碰插件管理器）：空/异常就是“没有插件主题”
        self._themes_provider = themes_provider
        # 缓存清理与主窗共用一个后台 worker（没有就自己建一个）
        self._janitor = janitor or CacheJanitor(self)
        self._janitor.done.connect(self._on_cache_cleaned)
        self.setObjectName("SettingsDialog")
        self._widgets: dict[str, QtWidgets.QWidget] = {}
        self._color_btns: dict[str, QtWidgets.QPushButton] = {}
        self._build()
        # 在对话框开着的时候从曲线页“主题”按钮改主题，这边也要跟着动
        self.s.changed.connect(self._on_setting_changed)
        self._size_to_content()

    def _refresh_cells_label(self) -> None:
        """把"当前到底按几 S 判定"说清楚：手动优先，自动从哪来的，还是识别失败。"""
        w = self._widgets.get("cell_count")
        manual = int(w.value()) if isinstance(w, QtWidgets.QSpinBox) else 0
        info: dict = {}
        if self._cells_provider is not None:
            try:
                info = dict(self._cells_provider() or {})
            except Exception:
                log.debug("取电芯数信息失败", exc_info=True)
                info = {}
        auto = info.get("cells")
        try:
            auto_n = int(auto) if auto else 0
        except (TypeError, ValueError):
            auto_n = 0
        if manual > 0:
            txt = f"{manual}S（手动）"
            if auto_n and auto_n != manual:
                txt += f" — 自动识别是 {auto_n}S，已按手填的算"
            elif not auto_n:
                txt += " — 自动识别失败，按手填的算"
        elif auto_n:
            detail = str(info.get("detail") or "").strip()
            txt = f"{auto_n}S（自动）" + (f" — {detail}" if detail else "")
        else:
            detail = str(info.get("detail") or "没有可用的电压/参数证据").strip()
            txt = ("自动识别失败：" + detail
                   + " → 请把上面「电芯数」填成实际串数（如 14S），单芯阈值才会按它换算")
        ok = bool(manual > 0 or auto_n)
        self.lbl_cells.setText(txt)
        color = theme.readable_on(self.lbl_cells, "#1f7a3d" if ok else "#a15c00")
        self.lbl_cells.setStyleSheet(f"color:{color};")

    def _on_setting_changed(self, key: str, value: Any) -> None:
        if key == "mode_colors":
            if hasattr(self, "_mode_btns"):
                self._refresh_mode_colors()
            return
        btn = self._color_btns.get(key)
        if btn is not None:
            self._paint_color_button(key)
            return
        w = self._widgets.get(key)
        if w is None:
            return
        if isinstance(w, QtWidgets.QSpinBox) and w.value() != int(value):
            w.setValue(int(value))
        elif isinstance(w, QtWidgets.QDoubleSpinBox) and abs(w.value() - float(value)) > 1e-9:
            w.setValue(float(value))
        elif isinstance(w, QtWidgets.QComboBox) and w.currentData() != str(value):
            w.setCurrentIndex(max(0, w.findData(str(value))))
        elif isinstance(w, QtWidgets.QCheckBox) and w.isChecked() != bool(value):
            w.blockSignals(True)
            w.setChecked(bool(value))
            w.blockSignals(False)
        elif isinstance(w, QtWidgets.QLineEdit) and w.text() != str(value):
            w.blockSignals(True)
            w.setText(str(value))
            w.blockSignals(False)

    # -- 界面主题
    def _build_ui_theme(self, root: QtWidgets.QVBoxLayout) -> None:
        form = self._group(root, "界面主题（整个程序的配色）")
        row = QtWidgets.QHBoxLayout()
        self.cb_ui_theme = QtWidgets.QComboBox()
        for k in theme.UI_THEMES:
            self.cb_ui_theme.addItem(theme.UI_THEME_CN.get(k, k), k)
        # 插件主题接在内置项后面：选中即存 plugin:<pid>:<id>，应用失败由主窗回退默认
        extra = 0
        for t in self._plugin_themes():
            if not extra:
                self.cb_ui_theme.insertSeparator(self.cb_ui_theme.count())
            self.cb_ui_theme.addItem(f"插件：{t.get('name') or t.get('id')}",
                                     str(t.get("value") or ""))
            extra += 1
        self.cb_ui_theme.setCurrentIndex(
            max(0, self.cb_ui_theme.findData(str(self.s.get("ui_theme")))))
        self.cb_ui_theme.currentIndexChanged.connect(lambda _i: self._ui_theme_changed())
        self._widgets["ui_theme"] = self.cb_ui_theme
        row.addWidget(self.cb_ui_theme)
        self.lbl_scheme = QtWidgets.QLabel("")
        row.addWidget(self.lbl_scheme)
        row.addStretch(1)
        form.addRow("界面主题", self._wrap(row))

        crow = QtWidgets.QHBoxLayout()
        for key in theme.CUSTOM_KEYS:
            b = QtWidgets.QPushButton()
            b.setMinimumWidth(104)
            b.clicked.connect(lambda _c=False, k=key: self._pick_color(k))
            self._color_btns[key] = b
            crow.addWidget(b)
        crow.addStretch(1)
        self._wrap_custom = self._wrap(crow)
        form.addRow("自定义颜色", self._wrap_custom)
        for key in theme.CUSTOM_KEYS:
            self._paint_color_button(key)
        self._sync_custom_enabled()

        hint = QtWidgets.QLabel("自定义时曲线配色按“输入区底色”明暗自动选亮线/暗线；"
                                "“跟随系统”会在系统切深浅时跟着切。")
        hint.setWordWrap(True)
        # 不写 palette(mid)：深色下几乎看不清，辅助文字宁可正常色也不要“淡到看不见”
        form.addRow("", hint)

        row2 = QtWidgets.QHBoxLayout()
        self.cb_theme = QtWidgets.QComboBox()
        for k in THEMES:
            self.cb_theme.addItem(THEME_CN.get(k, k), k)
        self.cb_theme.setCurrentIndex(max(0, self.cb_theme.findData(str(self.s.get("theme")))))
        self.cb_theme.currentIndexChanged.connect(
            lambda _i: self.s.set("theme", self.cb_theme.currentData()))
        self._widgets["theme"] = self.cb_theme
        row2.addWidget(self.cb_theme)
        row2.addWidget(QtWidgets.QLabel("（也可在曲线页右上角“主题”按钮临时切换）"))
        row2.addStretch(1)
        form.addRow("曲线配色", self._wrap(row2))

    def _paint_color_button(self, key: str) -> None:
        b = self._color_btns.get(key)
        if b is None:
            return
        hexv = str(self.s.get(key))
        fg = "#ffffff" if theme.luminance(hexv) < 0.5 else "#111318"
        b.setText(f"{theme.CUSTOM_LABELS.get(key, key)}\n{hexv}")
        b.setStyleSheet(f"background:{hexv}; color:{fg}; border:1px solid palette(mid);"
                        f"padding:4px 6px;")
        b.setToolTip(theme.CUSTOM_HINTS.get(key, ""))

    def _sync_custom_enabled(self) -> None:
        is_custom = str(self.s.get("ui_theme")) == "custom"
        for b in self._color_btns.values():
            b.setEnabled(is_custom)
        try:
            self.lbl_scheme.setText(
                f"（系统当前：{'深色' if theme.system_scheme() == 'dark' else '浅色'}）")
        except Exception:                              # noqa: BLE001 提示文字不能拖垮对话框
            self.lbl_scheme.setText("")

    def _ui_theme_changed(self) -> None:
        self.s.set("ui_theme", str(self.cb_ui_theme.currentData()))
        self._sync_custom_enabled()

    def _plugin_themes(self) -> list:
        """主窗给的插件主题清单；没接/provider 抛异常一律当“没有”。"""
        fn = self._themes_provider
        if not callable(fn):
            return []
        try:
            data = fn() or []
        except Exception:                              # noqa: BLE001
            log.debug("取插件主题清单失败", exc_info=True)
            return []
        return [t for t in data if isinstance(t, dict) and t.get("value")]

    def _pick_color(self, key: str) -> None:
        cur = QtGui.QColor(str(self.s.get(key)))
        col = QtWidgets.QColorDialog.getColor(cur, self, theme.CUSTOM_LABELS.get(key, "颜色"))
        if col.isValid():
            self.s.set(key, col.name())

    # -- 布局
    def showEvent(self, ev) -> None:                        # noqa: N802 (Qt 命名)
        super().showEvent(ev)
        if not getattr(self, "_sized_once", False):
            self._sized_once = True
            # show 之后布局才是最终值；同步来一次，再用 0ms 定时器补一次
            QtCore.QTimer.singleShot(0, self._size_to_content)

    def _size_to_content(self) -> None:
        """按内容把窗口一次开够（用户要求：不出现滑动条，内容整页放得下）。

        先 ``adjustSize`` 让布局给出真实 sizeHint，再夹到屏幕可用区内；
        最小尺寸取内容的 82%，保证小屏上窗口还能再缩，不至于超出屏幕动不了。
        """
        # 构造期布局还没 polish/activate，sizeHint 会偏小（实测 1012×806 vs 真值 1206×862），
        # 窗口就会开成“刚好差一点”，把最右/最底的内容切掉。先强制走一遍再读。
        self.ensurePolished()
        lay = self.layout()
        if lay is not None:
            lay.activate()
        self.adjustSize()
        hint = self.sizeHint()
        scr = QtWidgets.QApplication.primaryScreen()
        try:
            cur = self.screen()
            if cur is not None:
                scr = cur
        except Exception:                        # noqa: BLE001
            pass
        avail = scr.availableGeometry() if scr is not None else QtCore.QRect(0, 0, 1600, 1000)
        # 预留系统标题栏与窗口边框余量，避免对话框底边被挤到桌面/任务栏外面。
        max_w = max(480, avail.width() - 32)
        max_h = max(420, avail.height() - 64)
        w = max(_MIN_W, min(hint.width() + 10, max_w))
        h = max(min(_MIN_H, max_h), min(hint.height() + 10, max_h))
        # 最小尺寸 = 内容尺寸：窗口不许被缩到看不全（没有滚动条兜底）。
        # 只有屏幕本身就比内容小时才让步到屏幕大小，否则窗口都拖不动。
        self.setMinimumSize(min(hint.width(), avail.width()),
                           min(hint.height(), avail.height()))
        self.resize(w, h)
        self._content_size = (int(hint.width()), int(hint.height()))
        # 把对话框居中并夹在可用屏幕内，防止从主窗偏下位置弹出时挤出桌面
        frame = self.frameGeometry()
        fw = max(w, frame.width())
        fh = max(h, frame.height())
        parent = self.parentWidget()
        if parent is not None and parent.isVisible():
            center = parent.frameGeometry().center()
        else:
            center = avail.center()
        x = max(avail.left() + 8, min(center.x() - fw // 2, avail.right() - fw - 8))
        y = max(avail.top() + 8, min(center.y() - fh // 2, avail.bottom() - fh - 8))
        self.move(int(x), int(y))

    def _build(self) -> None:
        root = QtWidgets.QVBoxLayout(self)
        # 不放滚动区（用户 2026-10-24：设置页不许出现滑动条，所有内容要在页内完整显示）：
        # 使用分页 QTabWidget 把「常规与告警」和「3D 地图」分开，保证每页一屏完整放下且不溢出桌面。
        tabs = QtWidgets.QTabWidget(self)
        self._tabs = tabs
        root.addWidget(tabs, 1)

        page_main = QtWidgets.QWidget(tabs)
        cols = QtWidgets.QHBoxLayout(page_main)
        cols.setContentsMargins(10, 10, 10, 10)
        cols.setSpacing(18)
        left = QtWidgets.QVBoxLayout()
        right = QtWidgets.QVBoxLayout()
        cols.addLayout(left, 1)
        cols.addLayout(right, 1)
        self._col_left, self._col_right = left, right
        self._body = page_main
        tabs.addTab(page_main, "常规与告警")

        page_3d = QtWidgets.QWidget(tabs)
        lay_3d = QtWidgets.QVBoxLayout(page_3d)
        lay_3d.setContentsMargins(10, 10, 10, 10)
        lay_3d.setSpacing(12)
        tabs.addTab(page_3d, "地图与 3D")

        self._build_ui_theme(left)


        # ---- 模式颜色（时间线飞行模式色带）----
        _nl = chr(10)          # 本组在前，_nl 在这里先备好（后面振动组还会再定义一次）
        form_mode = self._group(right, "模式颜色（时间线飞行模式色带）")
        grid_host = QtWidgets.QWidget()
        grid = QtWidgets.QGridLayout(grid_host)
        grid.setContentsMargins(0, 2, 0, 2)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(3)
        _MODE_COLS = 3                     # 18 个模式 → 6 行；单页放得下（不再滚动）
        self._mode_btns: dict[str, QtWidgets.QPushButton] = {}
        self._mode_labels: dict[str, QtWidgets.QLabel] = {}
        for i, name in enumerate(_modecolors.MODE_LADDER):
            # 直接按 4 列排（色块/名字 × 2），最后一列吃掉剩余宽度：
            # 用嵌套 layout 或定宽小部件都会把第二列顶到窗口边缘、名字被裁掉。
            btn = QtWidgets.QPushButton(grid_host)
            btn.setFixedSize(34, 16)
            btn.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(f"点击自定义 {name} 的颜色")
            btn.clicked.connect(lambda _c=False, n=name: self._pick_mode_color(n))
            lbl = QtWidgets.QLabel(name, grid_host)
            grid.addWidget(btn, i // _MODE_COLS, (i % _MODE_COLS) * 2)
            grid.addWidget(lbl, i // _MODE_COLS, (i % _MODE_COLS) * 2 + 1)
            self._mode_btns[name] = btn
            self._mode_labels[name] = lbl
        for _c in range(1, _MODE_COLS):        # 各列之间留出间隙
            grid.setColumnMinimumWidth(_c * 2, 16)
        grid.setColumnStretch(_MODE_COLS * 2, 1)   # 多余宽度给最右，别把列撑开
        form_mode.addRow(grid_host)

        row_mode = QtWidgets.QHBoxLayout()
        # 注意别叫"恢复默认"或任何含该短语的名字：对话框底部有全局"恢复默认"按钮，
        # 按文字找按钮的代码（含测试）会先命中这里、点错对象。
        self.btn_mode_reset = QtWidgets.QPushButton("全部还原为默认")
        self.btn_mode_reset.setToolTip("把所有模式颜色还原为按难度阶梯定义的默认方案")
        self.btn_mode_reset.clicked.connect(self._reset_mode_colors)
        self.lbl_mode_custom = QtWidgets.QLabel()
        self.lbl_mode_custom.setStyleSheet(f"color:{theme.readable_on(self.lbl_mode_custom, '#8a8f98')};")
        row_mode.addWidget(self.btn_mode_reset)
        row_mode.addWidget(self.lbl_mode_custom, 1)
        form_mode.addRow("", row_mode)
        self._refresh_mode_colors()

        form_tip = self._group(right, "悬浮提示（含曲线上的感叹号、时间线上的告警）")
        self._add_int(form_tip, "tip_seconds", 0, 3600, " 秒", "提示留存",
                      "鼠标停在感叹号/告警带上时，提示框停留多久。\n"
                      "0 = 不自动消失，移开鼠标才关闭。")
        self._widgets["tip_seconds"].setSpecialValueText("不自动消失（移开才关）")
        self._add_int(form_tip, "tip_delay_ms", 0, 3000, " ms", "提示延迟",
                      "鼠标停多久之后弹出提示。")
        self._add_int(form_tip, "tip_font_pt", 0, 28, " pt", "提示字号",
                      "只改提示框字号，不动界面其它字体；0 = 跟随系统。")
        self._widgets["tip_font_pt"].setSpecialValueText("跟随默认")

        form_chart = self._group(right, "曲线与时间线")
        self._add_int(form_chart, "lane_min_h", 70, 400, " px", "每道最小高",
                      "泳道多时靠滚动条展开，而不是把曲线压扁。低分辨率屏建议 150 以上。")
        self._add_float(form_chart, "badge_tol_px", 2.0, 40.0, " px", "徽标命中容差",
                        "鼠标离感叹号多远还算悬停在它上面。太小会“抓不住”提示。")
        self._add_int(form_chart, "refine_debounce_ms", 0, 3000, " ms", "放大重取数延迟",
                      "滚轮缩放/平移停手多久之后，按当前视图回内核重新取细数据。")

        form_alert = self._group(left, "告警阈值（振动）")
        _nl = chr(10)          # 用 chr(10) 拼行，避开反斜杠转义
        self._add_float(form_alert, "vibe_warn", 1, 200, " m/s²", "警告阈值",
                        "1 秒窗内任一轴振动峰值 ≥ 该值就报“振动超标（警告）”。" + _nl
                        + "参考值：ArduPilot 社区经验 X/Y 轴 < 30、Z 轴 < 60 m/s²，机型差异大。" + _nl
                        + "DataFlash 的 VIBE 单位已是 m/s²，不用换算；改完立即重算，不用重开日志。")
        self._add_float(form_alert, "vibe_crit", 1, 200, " m/s²", "严重阈值",
                        "高于该值报“严重”。必须大于警告阈值——" + _nl
                        + "把警告调得比严重还高时，严重档会自动抬到警告值（否则两档互相吃掉）。")
        _w = self._widgets["vibe_warn"]
        _c = self._widgets["vibe_crit"]
        _w.valueChanged.connect(lambda v: _c.setValue(max(float(v), _c.value())))
        note = QtWidgets.QLabel("阈值改动会立刻重算当前日志的告警，并更新告警页、时间线色带与地图。")
        note.setWordWrap(True)
        note.setStyleSheet(f"color:{theme.readable_on(note, '#8a8f98')};")
        form_alert.addRow("", note)

        form_batt = self._group(left, "告警阈值（电池）")
        _nb = chr(10)          # 同上，用 chr(10) 拼行，避开反斜杠转义
        self._add_int(form_batt, "cell_count", 0, 24, "S", "电芯数",
                      "几 S 电池，例如 14 就是 14S。0 = 自动识别（按 BATT_ARM_VOLT，"
                      + "或观测到的最高整包电压 ÷ 4.25V/芯 向上取整）。" + _nb
                      + "手填的数字优先于自动识别；改了立刻按新串数重算所有单芯阈值。")
        self._widgets["cell_count"].setSpecialValueText("自动")
        self.lbl_cells = QtWidgets.QLabel()
        self.lbl_cells.setWordWrap(True)
        self.lbl_cells.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        form_batt.addRow("当前采用", self.lbl_cells)
        self._widgets["cell_count"].valueChanged.connect(lambda _v: self._refresh_cells_label())
        self._add_float(form_batt, "cell_warn", 0, 60, " V/芯", "单芯警告",
                        "单芯电压低于该值报警，默认 3.3 V/芯。" + _nb
                        + "比较用的是“整包电压 ÷ 电芯数”，所以改电芯数会直接改变判定结果。" + _nb
                        + "日志本身记的就是单芯电压时直接比，不用除。")
        self._add_float(form_batt, "cell_crit", 0, 60, " V/芯", "单芯严重",
                        "单芯电压低于该值报“严重”，默认 3.1 V/芯。必须不高于单芯警告"
                        "（越低越严重），" + _nb + "填得比警告高会自动压回警告值。")
        self._add_float(form_batt, "pack_warn_v", 0, 200, " V", "整包警告",
                        "整包电压低于该值报警，0 = 不启用。" + _nb
                        + "按你的电池组填：4S≈14.0、6S≈21.0、12S≈42.0（按 3.5 V/芯算）。" + _nb
                        + "这条与“按参数/起转电压比例”的欠压判定并存，规则名不同。")
        self._add_float(form_batt, "pack_crit_v", 0, 200, " V", "整包严重",
                        "低于该值报“严重”，0 = 不启用。必须不高于整包警告。")
        for _k in ("cell_warn", "cell_crit"):
            self._widgets[_k].setSpecialValueText("自动")
        for _k in ("pack_warn_v", "pack_crit_v"):
            self._widgets[_k].setSpecialValueText("不启用")
        # 欠压“越低越严重”：严重档不许高于警告档，否则警告区间被吃空
        _cw, _cc = self._widgets["cell_warn"], self._widgets["cell_crit"]
        _cw.valueChanged.connect(lambda v: _cc.setValue(min(float(v) or 99.0, _cc.value())))
        _pw, _pc = self._widgets["pack_warn_v"], self._widgets["pack_crit_v"]
        _pw.valueChanged.connect(lambda v: _pc.setValue(min(float(v) or 999.0, _pc.value())))
        note_b = QtWidgets.QLabel("电池阈值同样即时重算；告警页、时间线色带与地图会一起更新。")
        note_b.setWordWrap(True)
        note_b.setStyleSheet(f"color:{theme.readable_on(note_b, '#8a8f98')};")
        form_batt.addRow("", note_b)
        self._refresh_cells_label()

        # ---- 3D 地图（独立分页，避免把常规页撑出桌面）
        form_3d = self._group(lay_3d, "视图、机身模型与显示")
        row_v = QtWidgets.QHBoxLayout()
        self.cb_map3d_view = QtWidgets.QComboBox()
        for val, txt in (("2d", "默认 2D"), ("3d", "默认 3D"), ("last", "记住上次")):
            self.cb_map3d_view.addItem(txt, val)
        self.cb_map3d_view.setCurrentIndex(max(
            0, self.cb_map3d_view.findData(str(self.s.get("map3d_default_view")))))
        self.cb_map3d_view.setToolTip("打开日志时先显示哪个视图。\n"
                                     "“记住上次”跟随你最后一次手动切换。")
        self.cb_map3d_view.currentIndexChanged.connect(
            lambda _i: self.s.set("map3d_default_view", self.cb_map3d_view.currentData()))
        self._widgets["map3d_default_view"] = self.cb_map3d_view
        row_v.addWidget(self.cb_map3d_view)
        row_v.addSpacing(10)
        row_v.addWidget(QtWidgets.QLabel("机型"))
        self.cb_map3d_model = QtWidgets.QComboBox()
        self.cb_map3d_model.addItem("自动（按日志参数）", "auto")
        for mid, label in _MAP3D_CHOICES_LIST:
            self.cb_map3d_model.addItem(label, mid)
        self.cb_map3d_model.setCurrentIndex(max(
            0, self.cb_map3d_model.findData(str(self.s.get("map3d_model")))))
        self.cb_map3d_model.setToolTip(
            "自动：按 FRAME_CLASS / FRAME_TYPE / Q_ENABLE / 固定翼特征参数识别\n"
            "手动：强制指定内置 3D 机型（不改日志数据）")
        self.cb_map3d_model.currentIndexChanged.connect(
            lambda _i: self.s.set("map3d_model", self.cb_map3d_model.currentData()))
        self._widgets["map3d_model"] = self.cb_map3d_model
        row_v.addWidget(self.cb_map3d_model, 1)
        form_3d.addRow("默认视图", self._wrap(row_v))

        row_c = QtWidgets.QHBoxLayout()
        self.sp_map3d_scale = QtWidgets.QDoubleSpinBox()
        self.sp_map3d_scale.setRange(0.2, 5.0)
        self.sp_map3d_scale.setDecimals(1)
        self.sp_map3d_scale.setSingleStep(0.1)
        self.sp_map3d_scale.setSuffix(" ×")
        self.sp_map3d_scale.setValue(float(self.s.get("map3d_model_scale")))
        self.sp_map3d_scale.setMinimumWidth(96)
        self.sp_map3d_scale.setMaximumWidth(116)
        self.sp_map3d_scale.setToolTip("机体模型相对画面尺寸的倍率；远看太小就调大。")
        self.sp_map3d_scale.valueChanged.connect(
            lambda v: self.s.set("map3d_model_scale", float(v)))
        self._widgets["map3d_model_scale"] = self.sp_map3d_scale
        row_c.addWidget(QtWidgets.QLabel("模型缩放"))
        row_c.addWidget(self.sp_map3d_scale)
        row_c.addSpacing(8)
        row_c.addWidget(QtWidgets.QLabel("着色"))
        self.cb_map3d_color = QtWidgets.QComboBox()
        for val, txt in (("track", "按轨迹"), ("alt", "按高度"), ("speed", "按速度"),
                         ("mode", "按飞行模式"), ("climb", "爬升率"),
                         ("vibe", "振动"), ("batt", "电压")):
            self.cb_map3d_color.addItem(txt, val)
        self.cb_map3d_color.setCurrentIndex(max(
            0, self.cb_map3d_color.findData(str(self.s.get("map3d_color")))))
        self.cb_map3d_color.currentIndexChanged.connect(
            lambda _i: self.s.set("map3d_color", self.cb_map3d_color.currentData()))
        self._widgets["map3d_color"] = self.cb_map3d_color
        row_c.addWidget(self.cb_map3d_color)
        row_c.addSpacing(8)
        row_c.addWidget(QtWidgets.QLabel("相机"))
        self.cb_map3d_cam = QtWidgets.QComboBox()
        for val, txt in (("orbit", "自由轨道"), ("follow", "跟随"), ("chase", "机尾追踪")):
            self.cb_map3d_cam.addItem(txt, val)
        self.cb_map3d_cam.setCurrentIndex(max(
            0, self.cb_map3d_cam.findData(str(self.s.get("map3d_camera")))))
        self.cb_map3d_cam.currentIndexChanged.connect(
            lambda _i: self.s.set("map3d_camera", self.cb_map3d_cam.currentData()))
        self._widgets["map3d_camera"] = self.cb_map3d_cam
        row_c.addWidget(self.cb_map3d_cam, 1)
        form_3d.addRow("显示", self._wrap(row_c))

        row_chk = QtWidgets.QHBoxLayout()
        for key, txt, tip in (
                ("map3d_drop_lines", "高度垂线",
                 "从轨迹向地面画垂线，强化低空离地高度感知。"),
                ("map3d_body_axes", "机体三轴", "红=右翼、绿=机头、蓝=机顶。"),
                ("map3d_speed_vector", "速度矢量", "在机体上叠加 ENU 速度方向。"),
                ("map3d_rfnd_profile", "RFND 剖面",
                 "按 u - rfnd_dist 叠加机载定高雷达反推的真实地面/障碍物剖面；"
                 "无 RFND/TERR 报文时自动隐藏。"),
                ("map3d_curtain", "高度帘幕", "半透明帘幕：轨迹到真实地形。"),
                ("map3d_trail_mode", "彗尾回放", "只亮最近 N 秒，其余半透明。"),
                ("map3d_show_waypoints", "规划航线", "显示 CMD 航点与 Home。")):
            cb = QtWidgets.QCheckBox(txt)
            cb.setChecked(bool(self.s.get(key)))
            cb.setToolTip(tip)
            cb.toggled.connect(lambda v, k=key: self.s.set(k, bool(v)))
            self._widgets[key] = cb
            row_chk.addWidget(cb)
            row_chk.addSpacing(8)
        row_chk.addStretch(1)
        form_3d.addRow("叠加", self._wrap(row_chk))

        row_p = QtWidgets.QHBoxLayout()
        row_p.addWidget(QtWidgets.QLabel("机体尺寸"))
        self.cb_map3d_size = QtWidgets.QComboBox()
        for val, txt in (("fixed_px", "固定像素（推荐）"),
                         ("boost", "距离放大"), ("real", "真实尺寸")):
            self.cb_map3d_size.addItem(txt, val)
        self.cb_map3d_size.setCurrentIndex(max(
            0, self.cb_map3d_size.findData(str(self.s.get("map3d_model_size_mode")))))
        self.cb_map3d_size.currentIndexChanged.connect(
            lambda _i: self.s.set("map3d_model_size_mode", self.cb_map3d_size.currentData()))
        self._widgets["map3d_model_size_mode"] = self.cb_map3d_size
        row_p.addWidget(self.cb_map3d_size)
        row_p.addSpacing(8)
        row_p.addWidget(QtWidgets.QLabel("垂线间距"))
        self.sp_map3d_spacing = QtWidgets.QDoubleSpinBox()
        self.sp_map3d_spacing.setRange(2.0, 50.0)
        self.sp_map3d_spacing.setDecimals(1)
        self.sp_map3d_spacing.setSingleStep(1.0)
        self.sp_map3d_spacing.setSuffix(" m")
        self.sp_map3d_spacing.setValue(float(self.s.get("map3d_drop_spacing_m")))
        self.sp_map3d_spacing.setMinimumWidth(104)
        self.sp_map3d_spacing.setMaximumWidth(124)
        self.sp_map3d_spacing.valueChanged.connect(
            lambda v: self.s.set("map3d_drop_spacing_m", float(v)))
        self._widgets["map3d_drop_spacing_m"] = self.sp_map3d_spacing
        row_p.addWidget(self.sp_map3d_spacing)
        row_p.addSpacing(8)
        row_p.addWidget(QtWidgets.QLabel("彗尾秒数"))
        self.sp_map3d_trail = QtWidgets.QDoubleSpinBox()
        self.sp_map3d_trail.setRange(2.0, 120.0)
        self.sp_map3d_trail.setDecimals(1)
        self.sp_map3d_trail.setSingleStep(1.0)
        self.sp_map3d_trail.setSuffix(" s")
        self.sp_map3d_trail.setValue(float(self.s.get("map3d_trail_sec")))
        self.sp_map3d_trail.setMinimumWidth(104)
        self.sp_map3d_trail.setMaximumWidth(124)
        self.sp_map3d_trail.valueChanged.connect(
            lambda v: self.s.set("map3d_trail_sec", float(v)))
        self._widgets["map3d_trail_sec"] = self.sp_map3d_trail
        row_p.addWidget(self.sp_map3d_trail)
        row_p.addStretch(1)
        form_3d.addRow("性能与尺寸", self._wrap(row_p))

        form_dem = self._group(lay_3d, "真实地形（DEM 高程）与缓存")
        row_t = QtWidgets.QHBoxLayout()
        self.chk_map3d_terrain = QtWidgets.QCheckBox("启用 DEM 真实地形")
        self.chk_map3d_terrain.setChecked(bool(self.s.get("map3d_terrain")))
        self.chk_map3d_terrain.setToolTip(
            "拉取 Terrarium DEM 高程瓦片并贴到地面网格；离线/超时自动退回平面影像。")
        self.chk_map3d_terrain.toggled.connect(
            lambda v: self.s.set("map3d_terrain", bool(v)))
        self._widgets["map3d_terrain"] = self.chk_map3d_terrain
        row_t.addWidget(self.chk_map3d_terrain)
        row_t.addSpacing(12)
        self.chk_map3d_anchor = QtWidgets.QCheckBox("起飞点贴地锚定")
        self.chk_map3d_anchor.setChecked(bool(self.s.get("map3d_terrain_anchor")))
        self.chk_map3d_anchor.setToolTip(
            "把 Home 点强制对齐到该处 DEM 高程，再叠加相对高度，避免 GPS/气压垂直偏差导致穿地或悬空。")
        self.chk_map3d_anchor.toggled.connect(
            lambda v: self.s.set("map3d_terrain_anchor", bool(v)))
        self._widgets["map3d_terrain_anchor"] = self.chk_map3d_anchor
        row_t.addWidget(self.chk_map3d_anchor)
        row_t.addSpacing(12)
        row_t.addWidget(QtWidgets.QLabel("地形夸张"))
        self.sp_map3d_exag = QtWidgets.QDoubleSpinBox()
        self.sp_map3d_exag.setRange(1.0, 5.0)
        self.sp_map3d_exag.setDecimals(1)
        self.sp_map3d_exag.setSingleStep(0.5)
        self.sp_map3d_exag.setSuffix(" ×")
        self.sp_map3d_exag.setValue(float(self.s.get("map3d_terrain_exag")))
        self.sp_map3d_exag.setMinimumWidth(96)
        self.sp_map3d_exag.setMaximumWidth(116)
        self.sp_map3d_exag.setToolTip("地形高度夸张倍率（1×–5×），只放大起伏，不改变贴地锚点。")
        self.sp_map3d_exag.valueChanged.connect(
            lambda v: self.s.set("map3d_terrain_exag", float(v)))
        self._widgets["map3d_terrain_exag"] = self.sp_map3d_exag
        row_t.addWidget(self.sp_map3d_exag)
        row_t.addSpacing(12)
        self.sp_map3d_z = QtWidgets.QDoubleSpinBox()
        self.sp_map3d_z.setRange(-50.0, 50.0)
        self.sp_map3d_z.setDecimals(1)
        self.sp_map3d_z.setSingleStep(1.0)
        self.sp_map3d_z.setSuffix(" m")
        self.sp_map3d_z.setValue(float(self.s.get("map3d_z_offset")))
        self.sp_map3d_z.setMinimumWidth(104)
        self.sp_map3d_z.setMaximumWidth(124)
        self.sp_map3d_z.setToolTip("整体 Z 偏移微调（米），修正气压/GPS 垂直偏差导致的穿地或悬空。")
        self.sp_map3d_z.valueChanged.connect(
            lambda v: self.s.set("map3d_z_offset", float(v)))
        self._widgets["map3d_z_offset"] = self.sp_map3d_z
        row_t.addWidget(QtWidgets.QLabel("Z 偏移"))
        row_t.addWidget(self.sp_map3d_z)
        row_t.addStretch(1)
        form_dem.addRow("地形参数", self._wrap(row_t))

        self.ed_map3d_dem = QtWidgets.QLineEdit(str(self.s.get("map3d_dem_url")))
        self.ed_map3d_dem.setMinimumWidth(260)
        self.ed_map3d_dem.setToolTip("Terrarium DEM 瓦片模板，必须含 {z}/{x}/{y}；"
                                    "留空或格式不对时自动用官方默认源。")
        self.ed_map3d_dem.editingFinished.connect(
            lambda: self.s.set("map3d_dem_url", self.ed_map3d_dem.text()))
        self._widgets["map3d_dem_url"] = self.ed_map3d_dem
        form_dem.addRow("DEM 源模板", self.ed_map3d_dem)

        # DEM 缓存信息（只读；清理由“缓存”组或手动删目录）
        try:
            from apmlog.ui import _dem as _demmod
            n_dem, b_dem = _demmod.dem_cache_usage()
            dem_txt = f"{n_dem} 个瓦片 · {b_dem / (1024 * 1024):.1f} MB"
            dem_path = _demmod.dem_cache_dir()
        except Exception:                            # noqa: BLE001
            dem_txt, dem_path = "不可用", ""
        row_dem = QtWidgets.QHBoxLayout()
        self.lbl_dem_cache = QtWidgets.QLabel(dem_txt)
        self.lbl_dem_cache.setToolTip(dem_path)
        self.lbl_dem_cache.setStyleSheet(
            f"color:{theme.readable_on(self.lbl_dem_cache, '#8a8f98')};")
        btn_dem = QtWidgets.QPushButton("打开目录")
        btn_dem.setToolTip(dem_path or "DEM 缓存目录不可用")
        btn_dem.clicked.connect(lambda: open_in_explorer(dem_path) if dem_path else None)
        row_dem.addWidget(self.lbl_dem_cache, 1)
        row_dem.addWidget(btn_dem)
        form_dem.addRow("DEM 缓存", self._wrap(row_dem))

        form_map = self._group(lay_3d, "地图与仪表")
        self._add_bool(form_map, "gauge_show", "显示左下角仪表（罗盘 / 姿态球）",
                       "读 ANG/ATT 的姿态报文。没有姿态报文的日志会退回用位移算的地面航迹方位，\n"
                       "并在读数里标出“地迹”。关掉就把左下角完全让给地图。")
        lay_3d.addStretch(1)

        form_dl = self._group(right, "飞控日志下载")
        self._add_int(form_dl, "dl_blocks", 1, 160, " ×90B", "每请求块数",
                      "真机（Copter 4.6.3 / USB CDC）扫参：120 块 ≈ 58 KB/s 且零重传零 CRC；\n"
                      "20 块只有 14 KB/s；≥200 块开始出现重复帧与 CRC 错。")

        form_cache = self._group(right, "缓存")
        lab = QtWidgets.QLabel(str(cache_dir()))
        lab.setWordWrap(True)
        lab.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        form_cache.addRow("解析缓存目录", lab)
        row2 = QtWidgets.QHBoxLayout()
        btn_open = QtWidgets.QPushButton("打开目录…")
        btn_open.clicked.connect(lambda: open_in_explorer(cache_dir()))
        btn_clear = QtWidgets.QPushButton("清除解析缓存…")
        btn_clear.setToolTip("删掉已解析日志的 npz/json 缓存；下次打开日志会重新解析（变慢一次）。")
        btn_clear.clicked.connect(self._clear_cache)
        self.lbl_cache = QtWidgets.QLabel("")
        self.lbl_cache.setStyleSheet(f"color:{theme.readable_on(self.lbl_cache, '#8a8f98')};")
        row2.addWidget(btn_open)
        row2.addWidget(btn_clear)
        row2.addWidget(self.lbl_cache, 1)
        form_cache.addRow("", self._wrap(row2))

        # --- 自动清理（整组只占两行，避开小屏上把整页顶出屏幕）
        row3 = QtWidgets.QHBoxLayout()
        chk = QtWidgets.QCheckBox("自动清理缓存")
        chk.setToolTip("开启后按右面的策略自动执行，不需要手动点。\n"
                       "每次启动程序时检查一次；改策略时也会立即检查。")
        chk.setChecked(bool(self.s.get("cache_auto_clean")))
        chk.toggled.connect(lambda v: self.s.set("cache_auto_clean", bool(v)))
        self._widgets["cache_auto_clean"] = chk
        self.cb_cache_policy = QtWidgets.QComboBox()
        for code, label in _cache.POLICIES.items():
            self.cb_cache_policy.addItem(label, code)
        want = str(self.s.get("cache_clean_policy"))
        codes = list(_cache.POLICIES)
        self.cb_cache_policy.setCurrentIndex(codes.index(want) if want in codes else 0)
        # 下拉项文案长（“超过 1 GB 清理一次”），别让它按内容把整页撑宽
        self.cb_cache_policy.setMinimumWidth(150)
        self.cb_cache_policy.setSizeAdjustPolicy(
            QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cb_cache_policy.setMinimumContentsLength(12)
        self.cb_cache_policy.setToolTip(
            "每 7 / 3 天：每隔 N 天清一次，删掉 N 天没用过的缓存（不会白删刚看过的）。\n"
            "超过 1 GB：每次启动看一眼，超了就从最久没用过的开始删到 1 GB 以下。")
        self._widgets["cache_clean_policy"] = self.cb_cache_policy
        self.sp_cache_days = QtWidgets.QSpinBox()
        self.sp_cache_days.setRange(0, 365)
        self.sp_cache_days.setSuffix(" 天")
        self.sp_cache_days.setValue(int(self.s.get("cache_custom_days")))
        self.sp_cache_days.setToolTip("自定义：超过这么多天没用过的缓存会被删（0 = 不看天数）")
        self.sp_cache_days.setMaximumWidth(92)
        self.sp_cache_mb = QtWidgets.QSpinBox()
        self.sp_cache_mb.setRange(0, 1024 * 1024)
        self.sp_cache_mb.setSuffix(" MB")
        self.sp_cache_mb.setSingleStep(128)
        self.sp_cache_mb.setValue(int(self.s.get("cache_custom_mb")))
        self.sp_cache_mb.setToolTip("自定义：总占用超过这个值时从最久没用过的开始删（0 = 不看容量）")
        self.sp_cache_mb.setMaximumWidth(104)
        self._widgets["cache_custom_days"] = self.sp_cache_days
        self._widgets["cache_custom_mb"] = self.sp_cache_mb
        self.btn_cache_now = QtWidgets.QPushButton("立即清理")
        self.btn_cache_now.setToolTip("不等触发条件，现在就跑一次（删除条件仍按当前策略）")
        row2.addWidget(self.btn_cache_now, 0)      # 与“清除解析缓存”放同一行，省高度
        row3.addWidget(chk)
        row3.addSpacing(8)
        row3.addWidget(self.cb_cache_policy, 3)
        row3.addWidget(self.sp_cache_days)
        row3.addWidget(self.sp_cache_mb)
        row3.addStretch(1)
        form_cache.addRow("自动清理", self._wrap(row3))

        self.lbl_clean = QtWidgets.QLabel("")
        self.lbl_clean.setToolTip("开启后：启动程序时按策略检查一次；触发条件与上次清理时间见这里")
        self.lbl_clean.setStyleSheet(f"color:{theme.readable_on(self.lbl_clean, '#8a8f98')};")
        form_cache.addRow("", self.lbl_clean)
        self.cb_cache_policy.currentIndexChanged.connect(self._on_cache_policy_changed)
        self.sp_cache_days.valueChanged.connect(self._on_cache_policy_changed)
        self.sp_cache_mb.valueChanged.connect(self._on_cache_policy_changed)
        self.btn_cache_now.clicked.connect(lambda: self._run_cache_clean(force=True))
        chk.toggled.connect(self._on_cache_policy_changed)

        foot = QtWidgets.QHBoxLayout()
        btn_reset = QtWidgets.QPushButton("恢复默认")
        btn_reset.clicked.connect(self._reset)
        btn_close = QtWidgets.QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        foot.addWidget(btn_reset)
        foot.addStretch(1)
        foot.addWidget(btn_close)
        left.addStretch(1)
        right.addStretch(1)
        root.addLayout(foot)
        self._sync_cache_controls()
        self._refresh_cache_size()

    def _add_bool(self, form: QtWidgets.QFormLayout, key: str, label: str, tip: str) -> None:
        cb = QtWidgets.QCheckBox(label)
        cb.setToolTip(tip)
        cb.setChecked(bool(self.s.get(key)))
        cb.toggled.connect(lambda v: self.s.set(key, v))
        self._widgets[key] = cb
        form.addRow("", cb)

    def _group(self, root: QtWidgets.QVBoxLayout, title: str) -> QtWidgets.QFormLayout:
        box = QtWidgets.QGroupBox(title)
        f = QtWidgets.QFormLayout(box)
        f.setLabelAlignment(QtCore.Qt.AlignmentFlag.AlignRight)
        f.setHorizontalSpacing(10)
        f.setVerticalSpacing(8)
        root.addWidget(box)
        return f

    def _wrap(self, lay: QtWidgets.QHBoxLayout) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        w.setLayout(lay)
        return w

    def _add_int(self, form: QtWidgets.QFormLayout, key: str, lo: int, hi: int, suffix: str,
                 label: str, tip: str) -> None:
        sp = QtWidgets.QSpinBox()
        sp.setRange(lo, hi)
        sp.setSuffix(suffix)
        sp.setValue(int(self.s.get(key)))
        sp.setToolTip(tip)
        sp.valueChanged.connect(lambda v: self.s.set(key, v))
        self._widgets[key] = sp
        form.addRow(label, sp)

    def _add_float(self, form: QtWidgets.QFormLayout, key: str, lo: float, hi: float,
                   suffix: str, label: str, tip: str) -> None:
        sp = QtWidgets.QDoubleSpinBox()
        sp.setRange(lo, hi)
        sp.setDecimals(1)
        sp.setSingleStep(0.5)
        sp.setSuffix(suffix)
        sp.setValue(float(self.s.get(key)))
        sp.setToolTip(tip)
        sp.valueChanged.connect(lambda v: self.s.set(key, v))
        self._widgets[key] = sp
        form.addRow(label, sp)

    # -- 动作
    def _reset(self) -> None:
        self.s.reset()
        self._reload_widgets()

    # ---- 模式颜色 ---------------------------------------------------- #

    def _pick_mode_color(self, name: str) -> None:
        """点色块 → 取色对话框。改完只动这一个模式，时间线立刻重画。"""
        cur = QtGui.QColor(self.s.mode_color(name))
        col = QtWidgets.QColorDialog.getColor(cur, self, f"{name} 的颜色")
        if not col.isValid():
            return
        self.s.set_mode_color(name, col.name())
        self._refresh_mode_colors()

    def _reset_mode_colors(self) -> None:
        self.s.reset_mode_colors()
        self._refresh_mode_colors()

    def _paint_mode_btn(self, name: str) -> None:
        btn = self._mode_btns.get(name)
        if btn is None:
            return
        hexv = self.s.mode_color(name)
        ink = _modecolors.ink_on(hexv)
        custom = name in self.s.mode_color_overrides()
        btn.setStyleSheet(
            f"QPushButton{{background:{hexv};border:1px solid "
            f"{'#2f6fed' if custom else 'rgba(0,0,0,90)'};border-radius:3px;"
            f"color:{ink};font-size:7pt;}}")
        btn.setText("改" if custom else "")
        btn.setToolTip(f"{name}：{hexv}"
                       + ("（已自定义，点一下改）" if custom else "（默认，点一下自定义）"))

    def _refresh_mode_colors(self) -> None:
        for name in self._mode_btns:
            self._paint_mode_btn(name)
            lbl = self._mode_labels.get(name)
            if lbl is not None:
                lbl.setStyleSheet("font-weight:600;" if name in self.s.mode_color_overrides()
                                  else "")
        n = len(self.s.mode_color_overrides())
        self.lbl_mode_custom.setText(f"已自定义 {n} 个模式" if n else "全部为默认配色")
        self.btn_mode_reset.setEnabled(bool(n))

    def _reload_widgets(self) -> None:
        for key in theme.CUSTOM_KEYS:
            self._paint_color_button(key)
        self._sync_custom_enabled()
        for key, w in self._widgets.items():
            v = self.s.get(key)
            if isinstance(w, QtWidgets.QSpinBox):
                w.setValue(int(v))
            elif isinstance(w, QtWidgets.QDoubleSpinBox):
                w.setValue(float(v))
            elif isinstance(w, QtWidgets.QComboBox):
                w.setCurrentIndex(max(0, w.findData(str(v))))
            elif isinstance(w, QtWidgets.QCheckBox):
                w.setChecked(bool(v))
            elif isinstance(w, QtWidgets.QLineEdit):
                w.setText(str(v))
        if hasattr(self, "_mode_btns"):
            self._refresh_mode_colors()
        if hasattr(self, "sp_cache_days"):
            self._sync_cache_controls()
        self._refresh_cache_size()

    def _clear_cache(self) -> None:
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle("清除解析缓存")
        box.setText(f"要删掉 {cache_dir()} 下的解析缓存吗？")
        box.setInformativeText("日志本身不会被改动；下次打开同一份日志会重新解析（慢一次）。")
        box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Yes
                               | QtWidgets.QMessageBox.StandardButton.No)
        box.setDefaultButton(QtWidgets.QMessageBox.StandardButton.No)
        if box.exec() != int(QtWidgets.QMessageBox.StandardButton.Yes):
            return
        n, b = clear_parse_cache()
        try:
            from apmlog.core.model import human_size
            size = human_size(float(b))
        except Exception:                                     # noqa: BLE001
            size = f"{b} B"
        self.lbl_cache.setText(f"已清除 {n} 个文件，释放 {size}")
        self._refresh_cache_size()

    # -- 自动清理 ---------------------------------------------------------- #
    def _on_cache_policy_changed(self, *_args: Any) -> None:
        """策略/开关变了：落盘 → 同步灰态 → 立即按新策略检查一次。"""
        pol = str(self.cb_cache_policy.currentData() or "7d")
        if str(self.s.get("cache_clean_policy")) != pol:
            self.s.set("cache_clean_policy", pol)
        if int(self.s.get("cache_custom_days")) != int(self.sp_cache_days.value()):
            self.s.set("cache_custom_days", int(self.sp_cache_days.value()))
        if int(self.s.get("cache_custom_mb")) != int(self.sp_cache_mb.value()):
            self.s.set("cache_custom_mb", int(self.sp_cache_mb.value()))
        self._sync_cache_controls()
        self._refresh_cache_size()
        if not bool(self.s.get("cache_auto_clean")):
            return
        self._run_cache_clean(force=False)

    def _sync_cache_controls(self) -> None:
        custom = str(self.s.get("cache_clean_policy")) == "custom"
        self.sp_cache_days.setEnabled(custom)
        self.sp_cache_mb.setEnabled(custom)

    def _run_cache_clean(self, *, force: bool) -> None:
        started = self._janitor.run_async(force=force)
        if started:
            self.lbl_clean.setText("正在清理…")

    def _on_cache_cleaned(self, res: dict) -> None:
        """后台清理跑完：重新统计占用，并把“删了多少”写回界面。"""
        self._refresh_cache_size()
        if not res:
            self._refresh_clean_label()
            return
        if res.get("error"):
            self.lbl_clean.setText(str(res["error"]))
            return
        n = int(res.get("removed_entries") or 0)
        freed = int(res.get("freed") or 0)
        try:
            from apmlog.core.model import human_size
            freed_text = human_size(float(freed))
        except Exception:                                     # noqa: BLE001
            freed_text = f"{freed} B"
        if n:
            self.lbl_clean.setText(f"已清理 {n} 项，释放 {freed_text}")
        else:
            self.lbl_clean.setText("本次无需清理（没有满足条件的缓存）")
        self._refresh_clean_label(keep_status=True)

    def _refresh_clean_label(self, keep_status: bool = False) -> None:
        """自动清理状态：开没开、上次什么时候、下次看什么条件。"""
        if keep_status and self.lbl_clean.text().startswith("已清理"):
            status = self.lbl_clean.text()
        else:
            status = ""
        if not bool(self.s.get("cache_auto_clean")):
            self.lbl_clean.setText(status or "未开启（只在你点“立即”时清理）")
            return
        age, cap, interval = _cache.policy_conditions(self.s)
        bits: list[str] = []
        if interval:
            bits.append(f"每 {interval:g} 天检查，删 {age:g} 天未使用的")
        if cap:
            bits.append(f"超过 {cap / _cache.MB:.0f} MB 时从最久没用的开始删")
        last = float(self.s.get("cache_clean_last_ts") or 0.0)
        when = "从未" if last <= 0 else time.strftime("%Y-%m-%d %H:%M", time.localtime(last))
        tail = f"上次：{when}"
        self.lbl_clean.setText(status or f"{('；'.join(bits) or '无条件')}｜{tail}")

    def _refresh_cache_size(self) -> None:
        root = cache_dir()
        try:
            usage = _cache.scan(root)
            total, files, entries = usage.bytes, usage.files, usage.entries
        except Exception:                                     # noqa: BLE001
            total = files = entries = 0
        try:
            from apmlog.core.model import human_size
            size = human_size(float(total))
        except Exception:                                     # noqa: BLE001
            size = f"{total} B"
        self.lbl_cache.setText(f"当前占用 {size}（{entries} 份缓存 / {files} 个文件）")
        self._refresh_clean_label()
