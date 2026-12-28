# -*- coding: utf-8 -*-
"""apmlog.rpc —— 本地回环（127.0.0.1）实时 HTTP/JSON 调用端口与客户端。

面向 AI Agent 与自动化脚本，提供与运行中 APMLogViewer 桌面主窗交互的统一通道：
- 仅监听 ``127.0.0.1``（绝不暴露到局域网）；
- 每次启动生成随机 32 位十六进制 Bearer Token，写入 ``%LOCALAPPDATA%\\APMLogViewer\\rpc.json``；
- 所有 GUI 操作通过 Qt 自定义事件安全投递到主线程执行，带超时防死锁；
- 窗口关闭时自动停服并清理 ``rpc.json``。
"""
from __future__ import annotations

import hmac
import json
import logging
import math
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

from apmlog import __version__
from apmlog.core import reader as _rd

log = logging.getLogger(__name__)

DEFAULT_RPC_PORT = 18427
ENV_RPC_PORT = "APMLOG_RPC_PORT"
ENV_RPC_FILE = "APMLOG_RPC_FILE"
ENV_RPC_DISABLE = "APMLOG_NO_RPC"


def rpc_info_path() -> Path:
    """运行期端口发现文件（含 host / port / pid / token）。"""
    override = os.environ.get(ENV_RPC_FILE, "").strip()
    if override:
        return Path(override)
    return _rd.cache_root().parent / "rpc.json"


def _json_clean(obj: Any) -> Any:
    """把 NaN/Inf、numpy 标量/数组安全转为标准 JSON 值。"""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): _json_clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_clean(x) for x in obj]
    if hasattr(obj, "tolist"):
        try:
            return _json_clean(obj.tolist())
        except Exception:
            pass
    if hasattr(obj, "item"):
        try:
            return _json_clean(obj.item())
        except Exception:
            pass
    return str(obj)


# --------------------------------------------------------------------------- #
# Qt 主线程安全调度器（无死锁，带超时）
# --------------------------------------------------------------------------- #
def _make_dispatcher(parent: Any = None):
    from PySide6 import QtCore

    ev_type = QtCore.QEvent.Type(QtCore.QEvent.registerEventType())

    class _InvokeEvent(QtCore.QEvent):
        def __init__(self, fn: Callable[[], Any], done: threading.Event, box: dict[str, Any]) -> None:
            super().__init__(ev_type)
            self.fn = fn
            self.done = done
            self.box = box

    class _Dispatcher(QtCore.QObject):
        def event(self, ev: QtCore.QEvent) -> bool:       # noqa: N802
            if ev.type() == ev_type:
                try:
                    ev.box["result"] = ev.fn()            # type: ignore[attr-defined]
                except BaseException as exc:              # noqa: BLE001
                    ev.box["error"] = exc                 # type: ignore[attr-defined]
                finally:
                    ev.done.set()                         # type: ignore[attr-defined]
                return True
            return super().event(ev)

        def call(self, fn: Callable[[], Any], timeout: float = 30.0) -> Any:
            app = QtCore.QCoreApplication.instance()
            if app is None:
                raise RuntimeError("Qt 应用已退出")
            if QtCore.QThread.currentThread() == self.thread():
                return fn()
            done = threading.Event()
            box: dict[str, Any] = {}
            QtCore.QCoreApplication.postEvent(self, _InvokeEvent(fn, done, box))
            if not done.wait(timeout):
                raise TimeoutError(f"主线程执行超时（>{timeout:.0f}s）")
            if "error" in box:
                raise box["error"]
            return box.get("result")

    return _Dispatcher(parent)


# --------------------------------------------------------------------------- #
# 服务端
# --------------------------------------------------------------------------- #
class GuiRpcServer:
    """内嵌于 ``MainWindow`` 的本地 HTTP/JSON RPC 服务端。"""

    def __init__(
        self,
        win: Any,
        *,
        port: Optional[int] = None,
        info_path: Optional[Path] = None,
    ) -> None:
        self._win = win
        self._requested_port = port
        self._info_path = Path(info_path) if info_path is not None else rpc_info_path()
        self._token = secrets.token_hex(16)
        self._dispatcher = _make_dispatcher(win)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.host = "127.0.0.1"
        self.port = 0

    @property
    def token(self) -> str:
        return self._token

    @property
    def running(self) -> bool:
        return self._httpd is not None

    def start(self) -> int:
        if self._httpd is not None:
            return self.port
        req_port = self._requested_port
        if req_port is None:
            env_p = os.environ.get(ENV_RPC_PORT, "").strip()
            if env_p.isdigit():
                req_port = int(env_p)
            else:
                req_port = DEFAULT_RPC_PORT

        handler_cls = self._build_handler()
        try:
            httpd = ThreadingHTTPServer((self.host, int(req_port)), handler_cls)
        except OSError:
            if int(req_port) != 0:
                httpd = ThreadingHTTPServer((self.host, 0), handler_cls)
            else:
                raise
        httpd.daemon_threads = True
        self._httpd = httpd
        self.port = int(httpd.server_address[1])
        self._thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="apmlog-rpc",
            daemon=True,
        )
        self._thread.start()
        self._write_info()
        log.info("APMLogViewer 本地 RPC 已启动: http://%s:%d", self.host, self.port)
        return self.port

    def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                log.debug("RPC 停止异常", exc_info=True)
        self._remove_info()

    def _write_info(self) -> None:
        try:
            self._info_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "host": self.host,
                "port": self.port,
                "pid": os.getpid(),
                "token": self._token,
                "version": __version__,
                "started_at": time.time(),
            }
            self._info_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError:
            log.debug("写入 rpc.json 失败: %s", self._info_path, exc_info=True)

    def _remove_info(self) -> None:
        try:
            if self._info_path.is_file():
                data = json.loads(self._info_path.read_text(encoding="utf-8"))
                if int(data.get("pid", -1)) == os.getpid():
                    self._info_path.unlink(missing_ok=True)
        except Exception:
            pass

    # ------------------------------------------------------------ HTTP 路由 -- #
    def _build_handler(self):
        srv = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                log.debug("RPC %s", fmt % args)

            def _send(self, code: int, data: dict[str, Any]) -> None:
                raw = json.dumps(_json_clean(data), ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                auth = str(self.headers.get("Authorization") or "")
                tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                if not tok:
                    tok = str(self.headers.get("X-APMLog-Token") or "").strip()
                return bool(tok) and hmac.compare_digest(tok, srv._token)

            def _read_json_body(self) -> dict[str, Any]:
                n = int(self.headers.get("Content-Length") or "0")
                if n <= 0:
                    return {}
                if n > 8 * 1024 * 1024:
                    raise ValueError("请求体过大")
                raw = self.rfile.read(n).decode("utf-8", errors="replace")
                if not raw.strip():
                    return {}
                obj = json.loads(raw)
                if not isinstance(obj, dict):
                    raise ValueError("请求体必须为 JSON 对象")
                return obj

            def do_GET(self) -> None:                     # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                route = parsed.path.rstrip("/") or "/"
                qs = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                if route == "/health":
                    res = srv._dispatcher.call(srv._op_health, timeout=10.0)
                    self._send(200, res)
                    return
                if not self._check_auth():
                    self._send(401, {"ok": False, "error": "未授权：缺少或无效的 Bearer Token"})
                    return
                try:
                    res = srv._dispatch_get(route, qs)
                    self._send(200, {"ok": True, **res})
                except KeyError as exc:
                    self._send(404, {"ok": False, "error": str(exc)})
                except ValueError as exc:
                    self._send(400, {"ok": False, "error": str(exc)})
                except Exception as exc:                  # noqa: BLE001
                    log.debug("RPC GET %s 失败", route, exc_info=True)
                    self._send(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

            def do_POST(self) -> None:                    # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                route = parsed.path.rstrip("/") or "/"
                if not self._check_auth():
                    self._send(401, {"ok": False, "error": "未授权：缺少或无效的 Bearer Token"})
                    return
                try:
                    body = self._read_json_body()
                    res = srv._dispatch_post(route, body)
                    self._send(200, {"ok": True, **res})
                except KeyError as exc:
                    self._send(404, {"ok": False, "error": str(exc)})
                except (ValueError, FileNotFoundError) as exc:
                    self._send(400, {"ok": False, "error": str(exc)})
                except Exception as exc:                  # noqa: BLE001
                    log.debug("RPC POST %s 失败", route, exc_info=True)
                    self._send(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

        return _Handler

    # ------------------------------------------------------------ 业务实现 -- #
    def _dispatch_get(self, route: str, qs: dict[str, str]) -> dict[str, Any]:
        if route == "/state":
            return self._dispatcher.call(self._op_state)
        if route == "/plugins":
            return self._dispatcher.call(self._op_plugins)
        if route == "/log/stats":
            return self._dispatcher.call(self._op_log_stats)
        if route == "/log/params":
            return self._dispatcher.call(lambda: self._op_log_params(qs))
        if route == "/log/channels":
            return self._dispatcher.call(lambda: self._op_log_channels(qs))
        if route == "/log/events":
            return self._dispatcher.call(lambda: self._op_log_events(qs))
        if route == "/log/alerts":
            return self._dispatcher.call(self._op_log_alerts)
        if route == "/log/series":
            return self._dispatcher.call(lambda: self._op_log_series(qs))
        if route == "/log/track":
            return self._dispatcher.call(self._op_log_track)
        raise KeyError(f"未知 GET 端点: {route}")

    def _dispatch_post(self, route: str, body: dict[str, Any]) -> dict[str, Any]:
        if route == "/open":
            return self._dispatcher.call(lambda: self._op_open(body), timeout=120.0)
        if route == "/seek":
            return self._dispatcher.call(lambda: self._op_seek(body))
        if route == "/zoom":
            return self._dispatcher.call(lambda: self._op_zoom(body))
        if route == "/play":
            return self._dispatcher.call(lambda: self._op_play(body))
        if route == "/tab":
            return self._dispatcher.call(lambda: self._op_tab(body))
        if route == "/preset":
            return self._dispatcher.call(lambda: self._op_preset(body))
        if route == "/channel":
            return self._dispatcher.call(lambda: self._op_channel(body))
        if route == "/view3d":
            return self._dispatcher.call(lambda: self._op_view3d(body))
        if route == "/screenshot":
            return self._dispatcher.call(lambda: self._op_screenshot(body), timeout=30.0)
        if route == "/plugins/reload":
            return self._dispatcher.call(self._op_plugins_reload, timeout=30.0)
        if route == "/plugins/export":
            return self._dispatcher.call(lambda: self._op_plugins_export(body), timeout=60.0)
        raise KeyError(f"未知 POST 端点: {route}")

    def _op_health(self) -> dict[str, Any]:
        st = getattr(self._win, "store", None)
        return {
            "ok": True,
            "version": __version__,
            "pid": os.getpid(),
            "host": self.host,
            "port": self.port,
            "log_open": st is not None,
            "log_name": str(st.name) if st is not None else "",
        }

    def _op_state(self) -> dict[str, Any]:
        w = self._win
        st = getattr(w, "store", None)
        tabs = [w.tabs.tabText(i) for i in range(w.tabs.count())] if hasattr(w, "tabs") else []
        cur_tab = w.tabs.tabText(w.tabs.currentIndex()) if hasattr(w, "tabs") and w.tabs.count() else ""
        t0, t1 = (math.nan, math.nan)
        cur_t = math.nan
        try:
            t0, t1 = w.timeline.span()
            cur_t = float(getattr(w, "_cur_t", math.nan))
        except Exception:
            pass
        map_state = w.map.state() if hasattr(w, "map") and hasattr(w.map, "state") else {}
        return {
            "version": __version__,
            "pid": os.getpid(),
            "log": ({"name": st.name, "path": str(st.path), "stats": st.stats.as_dict()}
                    if st is not None else None),
            "tab": cur_tab,
            "tabs": tabs,
            "time": cur_t,
            "span": [t0, t1],
            "playing": bool(getattr(w, "_playing", False)),
            "preset": str(getattr(w, "_preset", "")),
            "map": map_state,
            "plugins": [p.as_dict() for p in w.plugins.plugins()] if hasattr(w, "plugins") else [],
            "exporters": [{"plugin": pid, "name": name}
                          for pid, name, _fn in (w.plugins.exporters() if hasattr(w, "plugins") else [])],
        }

    def _require_store(self):
        st = getattr(self._win, "store", None)
        if st is None:
            raise ValueError("当前未打开任何 .BIN 日志")
        return st

    def _op_open(self, body: dict[str, Any]) -> dict[str, Any]:
        path = str(body.get("path") or "").strip()
        if not path:
            raise ValueError("缺少参数 path")
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"日志文件不存在: {path}")
        wait = bool(body.get("wait", True))
        force = bool(body.get("force", False))
        if wait and hasattr(self._win, "load_sync"):
            self._win.load_sync(str(p), force=force)
        else:
            self._win.load(str(p), force=force)
        st = getattr(self._win, "store", None)
        return {
            "opened": str(p),
            "waited": wait,
            "log_name": st.name if st is not None else p.name,
        }

    def _op_seek(self, body: dict[str, Any]) -> dict[str, Any]:
        if "t" not in body:
            raise ValueError("缺少参数 t")
        ok = bool(self._win.plugin_seek(float(body["t"])))
        if not ok:
            raise ValueError(f"无法定位到时刻 t={body['t']}（未打开日志或越界）")
        return {"t": float(body["t"])}

    def _op_zoom(self, body: dict[str, Any]) -> dict[str, Any]:
        if "t0" not in body or "t1" not in body:
            raise ValueError("缺少参数 t0 / t1")
        ok = bool(self._win.plugin_zoom(float(body["t0"]), float(body["t1"])))
        if not ok:
            raise ValueError("缩放区间无效或未打开日志")
        return {"t0": float(body["t0"]), "t1": float(body["t1"])}

    def _op_play(self, body: dict[str, Any]) -> dict[str, Any]:
        on = bool(body.get("on", True))
        ok = bool(self._win.plugin_play(on))
        if not ok:
            raise ValueError("未打开日志，无法播放")
        return {"playing": on}

    def _op_tab(self, body: dict[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or "").strip()
        if not name:
            raise ValueError("缺少参数 name")
        ok = bool(self._win.plugin_select_tab(name))
        if not ok:
            tabs = [self._win.tabs.tabText(i) for i in range(self._win.tabs.count())]
            raise KeyError(f"找不到标签页 {name!r}，可用：{tabs}")
        return {"tab": name}

    def _op_preset(self, body: dict[str, Any]) -> dict[str, Any]:
        pid = str(body.get("id") or body.get("preset") or "").strip()
        if not pid:
            raise ValueError("缺少参数 id")
        ok = bool(self._win.plugin_set_preset(pid))
        if not ok:
            raise KeyError(f"未知预设视图: {pid!r}")
        return {"preset": pid}

    def _op_channel(self, body: dict[str, Any]) -> dict[str, Any]:
        key = str(body.get("key") or body.get("channel") or "").strip()
        if not key:
            raise ValueError("缺少参数 key")
        ok = bool(self._win.plugin_add_channel(key))
        if not ok:
            raise ValueError(f"无法添加通道: {key!r}")
        return {"channel": key}

    def _op_view3d(self, body: dict[str, Any]) -> dict[str, Any]:
        mp = self._win.map
        if "mode" in body and body["mode"]:
            mp.set_view_mode(str(body["mode"]), remember=False)
        v3 = getattr(mp, "_view3d", None)
        if v3 is not None:
            opts = body.get("options")
            if isinstance(opts, dict) and opts:
                v3.set_options(opts)
            if "camera" in body and body["camera"]:
                v3.set_options({"map3d_camera": str(body["camera"])})
            if "preset" in body and body["preset"]:
                v3._preset(str(body["preset"]))
            changed_cam = False
            for k in ("yaw", "pitch", "distance"):
                if k in body and body[k] is not None:
                    setattr(v3._cam, k, float(body[k]))
                    changed_cam = True
            if changed_cam:
                v3._update_hud()
                v3.update()
        return {"map": mp.state()}

    def _op_screenshot(self, body: dict[str, Any]) -> dict[str, Any]:
        path = str(body.get("path") or "").strip()
        if not path:
            raise ValueError("缺少参数 path")
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        target = str(body.get("target") or "window").lower()
        if target == "map":
            ok = bool(self._win.map.export_png(str(out)))
        elif target == "plot":
            ok = bool(self._win.plugin_export_png(str(out)))
        else:
            ok = bool(self._win.grab().save(str(out), "PNG"))
        if not ok or not out.is_file():
            raise RuntimeError(f"截图保存失败: {out}")
        return {"path": str(out), "bytes": out.stat().st_size, "target": target}

    def _op_log_stats(self) -> dict[str, Any]:
        st = self._require_store()
        return {
            "file": st.name,
            "path": str(st.path),
            "stats": st.stats.as_dict(),
            "track": st.meta.get("track"),
            "modes": [{"t0": float(a), "t1": float(b), "mode": str(m)} for a, b, m in st.modes()],
        }

    def _op_log_params(self, qs: dict[str, str]) -> dict[str, Any]:
        st = self._require_store()
        prefix = str(qs.get("prefix") or "").strip().upper()
        changed_only = str(qs.get("changed") or "").lower() in ("1", "true", "yes")
        out: dict[str, Any] = {}
        for k, (val, dfl) in sorted(st.params().items()):
            if prefix and not str(k).upper().startswith(prefix):
                continue
            if changed_only and (dfl is None or abs(float(val) - float(dfl)) < 1e-9):
                continue
            out[str(k)] = {"value": float(val), "default": None if dfl is None else float(dfl)}
        return {"count": len(out), "params": out}

    def _op_log_channels(self, qs: dict[str, str]) -> dict[str, Any]:
        st = self._require_store()
        tp = qs.get("type") or None
        items = [
            {
                "key": c.key.key, "label": c.key.label, "type": c.key.type,
                "field": c.key.field, "count": c.count, "rate": c.rate,
                "unit": c.unit, "vmin": c.vmin, "vmax": c.vmax,
            }
            for c in st.channel_infos(tp)
        ]
        return {"count": len(items), "channels": items}

    def _op_log_events(self, qs: dict[str, str]) -> dict[str, Any]:
        st = self._require_store()
        kinds = [k.strip().upper() for k in qs["kinds"].split(",") if k.strip()] if qs.get("kinds") else None
        sev = qs.get("severity") or None
        t0 = float(qs["t0"]) if "t0" in qs else None
        t1 = float(qs["t1"]) if "t1" in qs else None
        if "around" in qs:
            ar = float(qs["around"])
            win = float(qs.get("window", "15.0"))
            t0, t1 = ar - win, ar + win
        evs = [e.as_dict() for e in st.events(kinds=kinds, severity_min=sev, t0=t0, t1=t1)]
        return {"count": len(evs), "events": evs}

    def _op_log_alerts(self) -> dict[str, Any]:
        st = self._require_store()
        hits = [a.as_dict() for a in st.alerts()]
        return {"count": len(hits), "alerts": hits}

    def _op_log_series(self, qs: dict[str, str]) -> dict[str, Any]:
        from apmlog.core.model import ChannelKey
        st = self._require_store()
        ch = str(qs.get("channel") or "").strip()
        if not ch:
            raise ValueError("缺少参数 channel")
        t0 = float(qs["t0"]) if "t0" in qs else None
        t1 = float(qs["t1"]) if "t1" in qs else None
        mp = int(qs["max_points"]) if "max_points" in qs else 2000
        s = st.series(ChannelKey.parse(ch), t0, t1, mp)
        include_pts = str(qs.get("points") or "").lower() in ("1", "true", "yes")
        res: dict[str, Any] = {"channel": s.key.label, "unit": s.unit, "n": s.n, "stats": s.stats()}
        if include_pts:
            res["t"] = s.t.tolist()
            res["v"] = s.v.tolist()
        return res

    def _op_log_track(self) -> dict[str, Any]:
        st = self._require_store()
        tr = st.track()
        return {
            "kind": tr.kind, "source": list(tr.src_names), "n_points": tr.n_points,
            "distance": tr.distance, "max_speed": tr.max_speed,
            "home": tr.home, "origin": tr.origin, "note": tr.note,
        }

    def _op_plugins(self) -> dict[str, Any]:
        mgr = self._win.plugins
        return {
            "plugins": [p.as_dict() for p in mgr.plugins()],
            "tabs": [{"plugin": pid, "title": title} for pid, title, _w in mgr.tabs()],
            "exporters": [{"plugin": pid, "name": name} for pid, name, _fn in mgr.exporters()],
        }

    def _op_plugins_reload(self) -> dict[str, Any]:
        self._win.plugins.load_all()
        return self._op_plugins()

    def _op_plugins_export(self, body: dict[str, Any]) -> dict[str, Any]:
        mgr = self._win.plugins
        want_pid = str(body.get("plugin") or "").strip()
        want_exp = str(body.get("exporter") or "").strip()
        out_path = str(body.get("path") or body.get("out") or "").strip()
        if not out_path:
            raise ValueError("缺少参数 path")
        exps = mgr.exporters()
        matches = [
            (pid, name, fn) for pid, name, fn in exps
            if (not want_pid or pid == want_pid)
            and (not want_exp or name == want_exp or want_exp in name)
        ]
        if not matches:
            avail = [{"plugin": pid, "name": name} for pid, name, _fn in exps]
            raise KeyError(f"未找到匹配的插件导出器（plugin={want_pid!r}, exporter={want_exp!r}），可用：{avail}")
        if len(matches) > 1 and not (want_pid and want_exp):
            avail = [{"plugin": pid, "name": name} for pid, name, _fn in matches]
            raise ValueError(f"匹配到多个导出器，请指定 plugin 和 exporter：{avail}")
        pid, name, fn = matches[0]
        ok, msg = mgr.run_exporter(pid, name, fn, out_path)
        if not ok:
            raise RuntimeError(msg)
        return {"plugin": pid, "exporter": name, "path": out_path, "message": msg}


# --------------------------------------------------------------------------- #
# 客户端辅助（供 CLI 与外部 Agent 脚本直接调用）
# --------------------------------------------------------------------------- #
def discover_rpc(info_path: Optional[Path] = None, timeout: float = 2.0) -> Optional[dict[str, Any]]:
    """读取 ``rpc.json`` 并探活 ``/health``；若进程已退出返回 ``None``。"""
    fp = Path(info_path) if info_path is not None else rpc_info_path()
    if not fp.is_file():
        return None
    try:
        info = json.loads(fp.read_text(encoding="utf-8"))
        host = str(info.get("host") or "127.0.0.1")
        port = int(info["port"])
        req = urllib.request.Request(f"http://{host}:{port}/health", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        if health.get("ok"):
            return {**info, "health": health}
    except Exception:
        return None
    return None


def rpc_request(
    method: str,
    endpoint: str,
    body: Optional[dict[str, Any]] = None,
    *,
    info_path: Optional[Path] = None,
    port: Optional[int] = None,
    token: Optional[str] = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """向正在运行的 APMLogViewer 本地 RPC 发送请求并返回 JSON 字典。"""
    host = "127.0.0.1"
    if port is None or token is None:
        info = discover_rpc(info_path)
        if info is None:
            raise ConnectionError("未检测到正在运行的 APMLogViewer 实例（可先执行 `apmlog gui launch` 启动）")
        host = str(info.get("host") or "127.0.0.1")
        port = int(port if port is not None else info["port"])
        token = str(token if token is not None else info.get("token") or "")

    ep = endpoint if endpoint.startswith("/") else f"/{endpoint}"
    url = f"http://{host}:{port}{ep}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=data, method=method.upper(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            err = json.loads(raw)
        except Exception:
            err = {"ok": False, "error": raw or str(exc)}
        raise RuntimeError(f"HTTP {exc.code}: {err.get('error', raw)}") from exc


__all__ = [
    "DEFAULT_RPC_PORT", "ENV_RPC_PORT", "ENV_RPC_FILE", "ENV_RPC_DISABLE",
    "GuiRpcServer", "rpc_info_path", "discover_rpc", "rpc_request",
]
