# -*- coding: utf-8 -*-
"""apmlog CLI —— 离线日志分析 + 插件执行 + 本地实时 GUI RPC 统一 Agent 入口。

离线分析示例::

    apmlog scan "C:\\path\\to\\logs" --json
    apmlog stats  00000165.BIN
    apmlog params 00000165.BIN --prefix BATT --json
    apmlog channels 00000165.BIN --type BAT --json
    apmlog series 00000165.BIN --channel "BAT#0.Volt" --csv out.csv
    apmlog events 00000165.BIN --kinds EV,ERR --json
    apmlog alerts 00000165.BIN --json
    apmlog track  2026-10-16.bin --json
    apmlog plugin list --json
    apmlog plugin export 2026-12-18.bin --plugin my_plugin --exporter report --out out.xlsx --json

实时操控已打开的桌面 GUI（经 127.0.0.1 HTTP/JSON RPC 端口）::

    apmlog gui status
    apmlog gui launch "C:\\path\\to\\log.bin"
    apmlog gui open   "C:\\path\\to\\log.bin"
    apmlog gui seek   120.5
    apmlog gui tab    "轨迹地图"
    apmlog gui view3d --mode 3d --preset iso
    apmlog gui screenshot view.png --target map
    apmlog gui export --plugin my_plugin --exporter report --out out.xlsx
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

from apmlog.core.model import ChannelKey, human_size
from apmlog.core.store import LogStore
from apmlog.rpc import _json_clean, discover_rpc, rpc_request

BIN_EXT = (".bin",)


def _emit_json(obj: Any) -> None:
    print(json.dumps(_json_clean(obj), ensure_ascii=False, indent=1))


def _find_logs(target: str | Path) -> list[Path]:
    p = Path(target)
    if p.is_dir():
        return sorted((f for f in p.rglob("*") if f.suffix.lower() in BIN_EXT and f.is_file()),
                      key=lambda f: f.stat().st_mtime)
    return [p] if p.exists() else []


def _open(path: Path, args: argparse.Namespace) -> LogStore:
    def prog(fr: float, msg: str) -> None:
        if not args.quiet:
            print(f"  [{fr * 100:5.1f}%] {msg}", end="\r" if args.no_tty else "", flush=True,
                  file=sys.stderr)
    st = LogStore.open(path, cache_dir=args.cache, progress=None if args.quiet else prog,
                       force=args.refresh, codebook_path=args.codebook)
    if not args.quiet and not args.no_tty:
        print(file=sys.stderr)
    return st


# --------------------------------------------------------------------------- #
# 离线内核命令
# --------------------------------------------------------------------------- #
def cmd_scan(args: argparse.Namespace) -> int:
    logs: list[Path] = []
    for t in args.paths:
        logs.extend(_find_logs(t))
    if not logs:
        print("未找到 .BIN 日志", file=sys.stderr)
        return 2
    rows: list[dict[str, Any]] = []
    t0 = time.time()
    for p in logs:
        try:
            st = _open(p, args)
            s = st.stats
            al = [] if args.no_alerts else st.alerts(args.rules)
            rows.append({
                "name": st.name, "path": str(p), "size": s.size_bytes,
                "duration": s.duration, "firmware": s.firmware, "frame": s.frame_type,
                "types": s.n_types, "messages": s.n_messages, "params": s.n_params,
                "events": s.n_events, "pos_kind": st.meta.get("track", {}).get("kind", "none"),
                "pos_source": st.meta.get("track", {}).get("source", ""),
                "max_alt": s.max_alt, "distance": s.distance,
                "crashes": s.crashes, "alerts": [a.as_dict() for a in al],
                "warnings": s.warnings,
            })
            if not args.json:
                print(_line(rows[-1]))
        except Exception as exc:
            rows.append({"name": p.name, "path": str(p), "error": f"{type(exc).__name__}: {exc}"})
            if not args.json:
                print(f"{p.name:<34} 解析失败: {type(exc).__name__}: {exc}")
    dt = time.time() - t0
    if args.json:
        _emit_json({"total": len(logs), "seconds": round(dt, 2), "items": rows})
    else:
        ok = [r for r in rows if "error" not in r]
        print(f"\n合计 {len(ok)}/{len(rows)} 成功，索引耗时 {dt:.1f}s"
              f"（{sum(r['size'] for r in ok) / max(dt, 1e-6) / 1e6:.1f} MB/s）")
    return 0


def _line(r: dict[str, Any]) -> str:
    dur = r.get("duration", float("nan"))
    return (f"{r['name']:<30} {human_size(r.get('size', 0)):>9} "
            f"{(f'{dur:.0f}s' if math.isfinite(dur) else '--'):>7} "
            f"{r.get('types', 0):>4}种 {r.get('messages', 0):>8}条 "
            f"位置={r.get('pos_kind', ''):<9}{r.get('pos_source', ''):<6} "
            f"告警{len(r.get('alerts', [])) if r.get('alerts') is not None else '-'} "
            f"{'★炸机' if r.get('crashes') else ''}")


def cmd_stats(args: argparse.Namespace) -> int:
    st = _open(Path(args.path), args)
    s = st.stats
    _emit_json({"file": st.name, "stats": s.as_dict(), "track": st.meta.get("track"),
                "bat_semantics": st.meta.get("bat_semantics"),
                "segments": st.meta.get("segments"), "codebook": st.cb.provenance,
                "cache": str(st.cache_dir), "built_in_s": st.meta.get("seconds")})
    return 0


def cmd_params(args: argparse.Namespace) -> int:
    st = _open(Path(args.path), args)
    prefix = str(args.prefix or "").strip().upper()
    out: dict[str, dict[str, Any]] = {}
    for k, (val, dfl) in sorted(st.params().items()):
        if prefix and not str(k).upper().startswith(prefix):
            continue
        if args.changed and (dfl is None or abs(float(val) - float(dfl)) < 1e-9):
            continue
        out[str(k)] = {"value": float(val), "default": None if dfl is None else float(dfl)}
    if args.json:
        _emit_json({"file": st.name, "count": len(out), "params": out})
    else:
        for k, v in out.items():
            d_txt = "" if v["default"] is None else f" (default={v['default']:g})"
            print(f"{k:<24} = {v['value']:g}{d_txt}")
        print(f"共 {len(out)} 项参数")
    return 0


def cmd_channels(args: argparse.Namespace) -> int:
    st = _open(Path(args.path), args)
    rows: list[dict[str, Any]] = []
    for c in st.channel_infos(args.type):
        item: dict[str, Any] = {
            "key": c.key.key, "label": c.key.label, "type": c.key.type,
            "field": c.key.field, "count": c.count, "rate": c.rate,
            "unit": c.unit, "vmin": c.vmin, "vmax": c.vmax,
        }
        rng = ""
        if args.exact:
            try:
                s = st.channel_range(c.key)
                item["exact"] = s
                rng = f" min={s['min']:.3f} max={s['max']:.3f} mean={s['mean']:.3f} rms={s['rms']:.3f}"
            except Exception as exc:
                rng = f" (量程不可用: {exc})"
        elif math.isfinite(c.vmin):
            rng = f" min={c.vmin:.3f} max={c.vmax:.3f}"
        rows.append(item)
        if not args.json:
            print(f"{c.key.label:<28} n={c.count:<8} rate={c.rate:6.1f}Hz unit={c.unit or '-':<6}{rng}")
    if args.json:
        _emit_json({"file": st.name, "count": len(rows), "channels": rows})
    return 0


def cmd_series(args: argparse.Namespace) -> int:
    st = _open(Path(args.path), args)
    key = ChannelKey.parse(args.channel)
    s = st.series(key, args.t0, args.t1, args.max_points)
    if args.csv:
        with open(args.csv, "w", encoding="utf-8", newline="") as fh:
            fh.write("t_s,%s\n" % key.label)
            for a, b in zip(s.t, s.v):
                fh.write(f"{a:.6f},{b if math.isfinite(b) else ''}\n")
        if args.json:
            _emit_json({"channel": key.label, "csv": args.csv, "rows": s.n})
        else:
            print(f"已写 {args.csv}（{s.n} 行）")
    else:
        payload: dict[str, Any] = {"channel": key.label, "n": s.n, "unit": s.unit, **s.stats()}
        if getattr(args, "points", False):
            payload["t"] = s.t.tolist()
            payload["v"] = s.v.tolist()
        _emit_json(payload)
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    st = _open(Path(args.path), args)
    kinds = [k.strip().upper() for k in args.kinds.split(",")] if args.kinds else None
    t0 = t1 = None
    if args.around is not None:
        t0, t1 = args.around - args.window, args.around + args.window
    evs = st.events(kinds=kinds, severity_min=args.severity, t0=t0, t1=t1)
    if args.json:
        _emit_json({"file": st.name, "count": len(evs), "events": [e.as_dict() for e in evs]})
    else:
        for e in evs:
            print(f"{e.t:9.3f}s {e.kind:<5} {e.severity:<8} {e.display}")
        print(f"共 {len(evs)} 条")
    return 0


def cmd_alerts(args: argparse.Namespace) -> int:
    st = _open(Path(args.path), args)
    hits = st.alerts(args.rules)
    if args.json:
        _emit_json({"file": st.name, "count": len(hits), "alerts": [h.as_dict() for h in hits]})
    else:
        for h in hits:
            print(f"{h.severity:<9}{h.title:<26} "
                  f"t={'' if not math.isfinite(h.t0) else f'{h.t0:.1f}-{h.t1:.1f}s':<16}"
                  f"值={h.value if math.isfinite(h.value) else '-':>8} 阈={h.threshold if math.isfinite(h.threshold) else '-':>8} "
                  f"[{h.source}] {h.message}")
        print(f"\n共 {len(hits)} 条（震动+电量规则族，阈值出处见 [] ）")
    return 0


def cmd_track(args: argparse.Namespace) -> int:
    st = _open(Path(args.path), args)
    tr = st.track()
    if args.csv:
        with open(args.csv, "w", encoding="utf-8", newline="") as fh:
            fh.write("t_s,lat,lon,alt,east,north,up,speed\n")
            for i in range(tr.n_points):
                fh.write(",".join(f"{v:.5f}" for v in (tr.t[i], tr.lat[i], tr.lon[i], tr.alt[i],
                                                       tr.e[i], tr.n[i], tr.u[i], tr.speed[i])) + "\n")
    if args.json:
        info: dict[str, Any] = {
            "file": st.name, "kind": tr.kind, "source": list(tr.src_names),
            "points": tr.n_points, "distance": tr.distance, "max_speed": tr.max_speed,
            "home": tr.home, "origin": tr.origin, "note": tr.note,
        }
        if tr.has_geodetic:
            info["lat_range"] = [float(tr.lat.min()), float(tr.lat.max())]
            info["lon_range"] = [float(tr.lon.min()), float(tr.lon.max())]
        if args.csv:
            info["csv"] = args.csv
        _emit_json(info)
    else:
        print(f"kind={tr.kind} source={tr.src_names} points={tr.n_points} "
              f"distance={tr.distance} max_speed={tr.max_speed} note={tr.note}")
        if tr.has_geodetic:
            print(f"lat {tr.lat.min():.6f}..{tr.lat.max():.6f} lon {tr.lon.min():.6f}..{tr.lon.max():.6f}")
        if args.csv:
            print(f"已写 {args.csv}")
    return 0


def cmd_link(args: argparse.Namespace) -> int:
    try:
        from apmlog.link import cli_main  # type: ignore
    except Exception as exc:
        print(f"link 模块尚未就绪或导入失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    return cli_main(args)


# --------------------------------------------------------------------------- #
# 无头离线插件执行（供 Agent 直接调用外部插件导出器）
# --------------------------------------------------------------------------- #
def _load_headless_plugins(store: Optional[LogStore] = None):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets
    from apmlog.plugins.manager import PluginManager

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(["apmlog-cli"])

    class _HeadlessHost:
        def __init__(self, st: Optional[LogStore]) -> None:
            self.store = st

    mgr = PluginManager(_HeadlessHost(store))
    mgr.load_all()
    return app, mgr


def cmd_plugin(args: argparse.Namespace) -> int:
    act = args.plugin_cmd
    if act == "list":
        _app, mgr = _load_headless_plugins(None)
        payload = {
            "dirs": [str(d) for d in mgr.dirs()],
            "plugins": [p.as_dict() for p in mgr.plugins()],
            "exporters": [{"plugin": pid, "name": name} for pid, name, _fn in mgr.exporters()],
        }
        if args.json:
            _emit_json(payload)
        else:
            for p in payload["plugins"]:
                print(f"{p['id']:<22} {p['status']:<10} v{p['version'] or '-':<8} {p['name']} ({', '.join(p['provides'])})")
            if payload["exporters"]:
                print("\n可用导出器:")
                for ex in payload["exporters"]:
                    print(f"  - [{ex['plugin']}] {ex['name']}")
        return 0

    if act == "export":
        st = _open(Path(args.path), args)
        _app, mgr = _load_headless_plugins(st)
        want_pid = str(args.plugin or "").strip()
        want_exp = str(args.exporter or "").strip()
        exps = mgr.exporters()
        matches = [
            (pid, name, fn) for pid, name, fn in exps
            if (not want_pid or pid == want_pid)
            and (not want_exp or name == want_exp or want_exp in name)
        ]
        if not matches:
            avail = [{"plugin": pid, "name": name} for pid, name, _fn in exps]
            err = f"未找到匹配的插件导出器（plugin={want_pid!r}, exporter={want_exp!r}），可用：{avail}"
            if args.json:
                _emit_json({"ok": False, "error": err})
            else:
                print(err, file=sys.stderr)
            return 2
        if len(matches) > 1 and not (want_pid and want_exp):
            avail = [{"plugin": pid, "name": name} for pid, name, _fn in matches]
            err = f"匹配到多个导出器，请同时指定 --plugin 与 --exporter：{avail}"
            if args.json:
                _emit_json({"ok": False, "error": err})
            else:
                print(err, file=sys.stderr)
            return 2
        pid, name, fn = matches[0]
        ok, msg = mgr.run_exporter(pid, name, fn, str(args.out))
        if args.json:
            _emit_json({"ok": ok, "plugin": pid, "exporter": name, "out": str(args.out), "message": msg})
        else:
            print(msg if ok else f"导出失败：{msg}", file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1

    return 2


# --------------------------------------------------------------------------- #
# 实时操控运行中的桌面 GUI（127.0.0.1 HTTP/JSON RPC）
# --------------------------------------------------------------------------- #
def _find_gui_executable() -> list[str]:
    if getattr(sys, "frozen", False):
        here = Path(sys.executable).resolve().parent
        for cand in ("APMLogViewer.exe", "APMLogViewer"):
            p = here / cand
            if p.is_file():
                return [str(p)]
    return [sys.executable, "-m", "apmlog.app"]


def cmd_gui(args: argparse.Namespace) -> int:
    act = args.gui_cmd
    port = getattr(args, "port", None)
    token = getattr(args, "token", None)
    try:
        if act == "status":
            info = discover_rpc()
            if info is None:
                _emit_json({"ok": False, "running": False, "error": "未检测到正在运行的 APMLogViewer 实例"})
                return 1
            state = rpc_request("GET", "/state", port=port or info["port"], token=token or info.get("token"))
            _emit_json({"running": True, "host": info.get("host", "127.0.0.1"),
                        "port": info["port"], "pid": info.get("pid"), **state})
            return 0

        if act == "launch":
            existing = discover_rpc()
            if existing is not None and not args.force_new:
                if args.log:
                    res = rpc_request("POST", "/open", {"path": str(Path(args.log).resolve()), "wait": True})
                    _emit_json({"launched": False, "reused": True, "port": existing["port"], **res})
                else:
                    _emit_json({"ok": True, "launched": False, "reused": True,
                                "port": existing["port"], "pid": existing.get("pid")})
                return 0
            cmd = _find_gui_executable()
            if args.port:
                cmd += ["--rpc-port", str(args.port)]
            if args.log:
                cmd.append(str(Path(args.log).resolve()))
            kw: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
            if os.name == "nt":
                kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            else:
                kw["start_new_session"] = True
            proc = subprocess.Popen(cmd, **kw)
            deadline = time.monotonic() + float(args.timeout)
            info = None
            while time.monotonic() < deadline:
                info = discover_rpc()
                if info is not None and (args.port is None or int(info["port"]) == int(args.port)):
                    break
                time.sleep(0.25)
            if info is None:
                _emit_json({"ok": False, "error": f"启动超时（{args.timeout}s 内未检测到 RPC 端口就绪）", "pid": proc.pid})
                return 1
            _emit_json({"ok": True, "launched": True, "pid": info.get("pid", proc.pid),
                        "host": info.get("host", "127.0.0.1"), "port": info["port"]})
            return 0

        if act == "open":
            res = rpc_request("POST", "/open", {"path": str(Path(args.path).resolve()),
                                                "wait": not args.no_wait, "force": bool(args.force)},
                              port=port, token=token, timeout=180.0)
        elif act == "seek":
            res = rpc_request("POST", "/seek", {"t": float(args.t)}, port=port, token=token)
        elif act == "zoom":
            res = rpc_request("POST", "/zoom", {"t0": float(args.t0), "t1": float(args.t1)}, port=port, token=token)
        elif act == "play":
            res = rpc_request("POST", "/play", {"on": not args.off}, port=port, token=token)
        elif act == "tab":
            res = rpc_request("POST", "/tab", {"name": args.name}, port=port, token=token)
        elif act == "preset":
            res = rpc_request("POST", "/preset", {"id": args.id}, port=port, token=token)
        elif act == "channel":
            res = rpc_request("POST", "/channel", {"key": args.key}, port=port, token=token)
        elif act == "view3d":
            body: dict[str, Any] = {}
            for k in ("mode", "preset", "camera", "yaw", "pitch", "distance"):
                v = getattr(args, k, None)
                if v is not None:
                    body[k] = v
            res = rpc_request("POST", "/view3d", body, port=port, token=token)
        elif act == "screenshot":
            res = rpc_request("POST", "/screenshot",
                              {"path": str(Path(args.out).resolve()), "target": args.target},
                              port=port, token=token)
        elif act == "plugins":
            if args.reload:
                res = rpc_request("POST", "/plugins/reload", {}, port=port, token=token)
            else:
                res = rpc_request("GET", "/plugins", port=port, token=token)
        elif act == "export":
            res = rpc_request("POST", "/plugins/export", {
                "plugin": args.plugin or "", "exporter": args.exporter or "",
                "path": str(Path(args.out).resolve()),
            }, port=port, token=token, timeout=120.0)
        elif act == "call":
            body_obj = json.loads(args.body) if args.body else (None if args.method.upper() == "GET" else {})
            res = rpc_request(args.method.upper(), args.endpoint, body_obj, port=port, token=token)
        else:
            raise ValueError(f"未知 gui 子命令: {act}")

        _emit_json(res)
        return 0
    except Exception as exc:
        _emit_json({"ok": False, "error": str(exc)})
        return 1


# --------------------------------------------------------------------------- #
# CLI 参数解析
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="apmlog", description="APMLogViewer 离线分析与实时 Agent 控制 CLI")
    ap.add_argument("--cache", help="缓存目录（默认 %%LOCALAPPDATA%%\\APMLogViewer\\cache）")
    ap.add_argument("--codebook", help="码表 JSON 路径")
    ap.add_argument("--refresh", action="store_true", help="强制重建缓存")
    ap.add_argument("--quiet", action="store_true", help="不打印进度")
    ap.add_argument("--no-tty", action="store_true", help="进度换行输出（管道友好）")
    ap.add_argument("-v", "--verbose", action="store_true", help="DEBUG 日志")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("scan", help="批量索引并摘要")
    p.add_argument("paths", nargs="+")
    p.add_argument("--json", action="store_true")
    p.add_argument("--rules", help="告警配置 yaml")
    p.add_argument("--no-alerts", action="store_true")
    p.set_defaults(fn=cmd_scan)

    p = sub.add_parser("stats", help="单份日志概要（JSON）")
    p.add_argument("path")
    p.set_defaults(fn=cmd_stats)

    p = sub.add_parser("params", help="查询飞控参数")
    p.add_argument("path")
    p.add_argument("--prefix", help="按前缀过滤，如 BATT / FRAME")
    p.add_argument("--changed", action="store_true", help="只看非默认参数")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_params)

    p = sub.add_parser("channels", help="列出数值通道")
    p.add_argument("path")
    p.add_argument("--type", help="只看某类报文，如 VIBE / BAT")
    p.add_argument("--exact", action="store_true", help="逐通道精确算量程（慢）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_channels)

    p = sub.add_parser("series", help="取一条通道统计或序列")
    p.add_argument("path")
    p.add_argument("--channel", required=True)
    p.add_argument("--t0", type=float)
    p.add_argument("--t1", type=float)
    p.add_argument("--max-points", type=int, default=200000)
    p.add_argument("--csv")
    p.add_argument("--points", action="store_true", help="在 JSON 中包含 t/v 数组")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_series)

    p = sub.add_parser("events", help="事件时间线")
    p.add_argument("path")
    p.add_argument("--kinds", help="逗号分隔，如 ERR,MSG,ARM,EV")
    p.add_argument("--severity", choices=("info", "hint", "warn", "error", "critical"))
    p.add_argument("--around", type=float, help="只看该时刻附近")
    p.add_argument("--window", type=float, default=5.0)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_events)

    p = sub.add_parser("alerts", help="震动/电量告警")
    p.add_argument("path")
    p.add_argument("--rules", help="告警配置 yaml")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_alerts)

    p = sub.add_parser("track", help="位置轨迹")
    p.add_argument("path")
    p.add_argument("--csv")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_track)

    p = sub.add_parser("link", help="MAVLink 连接/下载（由 apmlog.link 提供）")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_link)

    # ---- plugin 无头执行 ----
    p_pl = sub.add_parser("plugin", help="无头查询或运行外部插件导出器")
    pl_sub = p_pl.add_subparsers(dest="plugin_cmd", required=True)
    p_pl_ls = pl_sub.add_parser("list", help="列出已发现插件与导出器")
    p_pl_ls.add_argument("--json", action="store_true")
    p_pl_ls.set_defaults(fn=cmd_plugin)

    p_pl_ex = pl_sub.add_parser("export", help="对指定日志运行插件导出器")
    p_pl_ex.add_argument("path", help=".BIN 日志路径")
    p_pl_ex.add_argument("--plugin", help="插件 id，如 my_plugin")
    p_pl_ex.add_argument("--exporter", help="导出器名称或关键字")
    p_pl_ex.add_argument("--out", required=True, help="输出文件路径")
    p_pl_ex.add_argument("--json", action="store_true")
    p_pl_ex.set_defaults(fn=cmd_plugin)

    # ---- gui 实时本地 RPC 操控 ----
    p_gui = sub.add_parser("gui", help="实时操控运行中的 APMLogViewer 桌面窗口（本地 RPC）")
    p_gui.add_argument("--port", type=int, default=None, help="显式指定 RPC 端口（默认自动读取 rpc.json）")
    p_gui.add_argument("--token", default=None, help="显式指定 Bearer Token")
    g_sub = p_gui.add_subparsers(dest="gui_cmd", required=True)

    g_sub.add_parser("status", help="查询运行中 GUI 状态与端口信息").set_defaults(fn=cmd_gui)

    g_ln = g_sub.add_parser("launch", help="后台启动桌面主窗并等待 RPC 端口就绪")
    g_ln.add_argument("log", nargs="?", help="可选：启动时直接打开的 .BIN 日志")
    g_ln.add_argument("--timeout", type=float, default=20.0)
    g_ln.add_argument("--force-new", action="store_true", help="即使已有实例也强制新开")
    g_ln.set_defaults(fn=cmd_gui)

    g_op = g_sub.add_parser("open", help="在当前 GUI 中打开日志")
    g_op.add_argument("path")
    g_op.add_argument("--no-wait", action="store_true")
    g_op.add_argument("--force", action="store_true")
    g_op.set_defaults(fn=cmd_gui)

    g_sk = g_sub.add_parser("seek", help="定位播放游标到指定秒数")
    g_sk.add_argument("t", type=float)
    g_sk.set_defaults(fn=cmd_gui)

    g_zm = g_sub.add_parser("zoom", help="缩放曲线时间窗")
    g_zm.add_argument("t0", type=float)
    g_zm.add_argument("t1", type=float)
    g_zm.set_defaults(fn=cmd_gui)

    g_pl = g_sub.add_parser("play", help="开始/停止播放")
    g_pl.add_argument("--off", action="store_true", help="停止播放（默认开始）")
    g_pl.set_defaults(fn=cmd_gui)

    g_tb = g_sub.add_parser("tab", help="切换主标签页（含已安装的插件页）")
    g_tb.add_argument("name")
    g_tb.set_defaults(fn=cmd_gui)

    g_pr = g_sub.add_parser("preset", help="切换曲线预设视图")
    g_pr.add_argument("id")
    g_pr.set_defaults(fn=cmd_gui)

    g_ch = g_sub.add_parser("channel", help="往曲线页叠加一条通道")
    g_ch.add_argument("key")
    g_ch.set_defaults(fn=cmd_gui)

    g_3d = g_sub.add_parser("view3d", help="控制 2D/3D 视图、相机与预设")
    g_3d.add_argument("--mode", choices=("2d", "3d"))
    g_3d.add_argument("--preset", choices=("top", "east", "north", "iso"))
    g_3d.add_argument("--camera", choices=("orbit", "follow", "chase"))
    g_3d.add_argument("--yaw", type=float)
    g_3d.add_argument("--pitch", type=float)
    g_3d.add_argument("--distance", type=float)
    g_3d.set_defaults(fn=cmd_gui)

    g_ss = g_sub.add_parser("screenshot", help="截取当前窗口 / 地图 / 曲线 PNG")
    g_ss.add_argument("out")
    g_ss.add_argument("--target", choices=("window", "map", "plot"), default="window")
    g_ss.set_defaults(fn=cmd_gui)

    g_pg = g_sub.add_parser("plugins", help="查看或热重载 GUI 中已加载的插件")
    g_pg.add_argument("--reload", action="store_true")
    g_pg.set_defaults(fn=cmd_gui)

    g_ex = g_sub.add_parser("export", help="调用 GUI 中已加载的插件导出器")
    g_ex.add_argument("--plugin", help="插件 id")
    g_ex.add_argument("--exporter", help="导出器名称或关键字")
    g_ex.add_argument("--out", required=True)
    g_ex.set_defaults(fn=cmd_gui)

    g_cl = g_sub.add_parser("call", help="直调任意本地 RPC HTTP 端点")
    g_cl.add_argument("method", choices=("GET", "POST", "get", "post"))
    g_cl.add_argument("endpoint", help="如 /state 或 /log/params?prefix=BATT")
    g_cl.add_argument("--body", help="POST JSON 字符串")
    g_cl.set_defaults(fn=cmd_gui)

    return ap


def main(argv: Optional[list[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
