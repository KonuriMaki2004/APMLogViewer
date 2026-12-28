# -*- coding: utf-8 -*-
"""tests/test_rpc_cli.py —— 本地实时 HTTP/JSON RPC 端口与 Agent CLI 回归测试。"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6 import QtCore, QtWidgets  # noqa: E402
from apmlog import cli as cli_mod  # noqa: E402
from apmlog import rpc as rpc_mod  # noqa: E402
from apmlog.app import MainWindow  # noqa: E402

APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])


def _run_in_thread_while_pumping(fn):
    """在后台线程发起 HTTP RPC 请求，同时主线程持续泵 Qt 事件循环。"""
    box: dict = {}
    done = threading.Event()

    def _worker():
        try:
            box["res"] = fn()
        except BaseException as exc:  # noqa: BLE001
            box["err"] = exc
        finally:
            done.set()

    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    while not done.is_set():
        APP.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 20)
        done.wait(0.01)
    if "err" in box:
        raise box["err"]
    return box["res"]


class TestGuiRpcAndAgentCli(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="apmlog_rpc_test_")
        self.addCleanup(self._td.cleanup)
        self._info_file = Path(self._td.name) / "rpc.json"
        self._prev_env = os.environ.get(rpc_mod.ENV_RPC_FILE)
        os.environ[rpc_mod.ENV_RPC_FILE] = str(self._info_file)
        self.addCleanup(self._restore_env)

    def _restore_env(self) -> None:
        if self._prev_env is None:
            os.environ.pop(rpc_mod.ENV_RPC_FILE, None)
        else:
            os.environ[rpc_mod.ENV_RPC_FILE] = self._prev_env

    def test_rpc_lifecycle_auth_and_endpoints(self) -> None:
        win = MainWindow()
        win.resize(900, 600)
        win.show()
        APP.processEvents()
        try:
            port = win.start_rpc(port=0)
            self.assertGreater(port, 0)
            self.assertTrue(self._info_file.is_file())

            # 1. 自动发现与 /health
            info = _run_in_thread_while_pumping(lambda: rpc_mod.discover_rpc(self._info_file))
            self.assertIsNotNone(info)
            self.assertEqual(int(info["port"]), port)
            self.assertTrue(info["health"]["ok"])

            # 2. 错 Token 必须返回 HTTP 401
            with self.assertRaises(RuntimeError) as ctx_err:
                _run_in_thread_while_pumping(
                    lambda: rpc_mod.rpc_request("GET", "/state", port=port, token="bad-token")
                )
            self.assertIn("401", str(ctx_err.exception))

            # 3. 正确 Token 查询 /state 与 /plugins
            st = _run_in_thread_while_pumping(lambda: rpc_mod.rpc_request("GET", "/state"))
            self.assertTrue(st["ok"])
            self.assertIn("轨迹地图", st["tabs"])

            pl = _run_in_thread_while_pumping(lambda: rpc_mod.rpc_request("GET", "/plugins"))
            self.assertTrue(pl["ok"])
            self.assertIsInstance(pl["plugins"], list)

            # 4. 切换标签页 + 截图
            tb = _run_in_thread_while_pumping(
                lambda: rpc_mod.rpc_request("POST", "/tab", {"name": "曲线"})
            )
            self.assertEqual(tb["tab"], "曲线")
            shot = Path(self._td.name) / "shot.png"
            ss = _run_in_thread_while_pumping(
                lambda: rpc_mod.rpc_request("POST", "/screenshot", {"path": str(shot), "target": "window"})
            )
            self.assertTrue(ss["ok"])
            self.assertTrue(shot.is_file() and shot.stat().st_size > 1000)

            # 5. 若通过环境变量提供了真实日志，测 /open + /log/params + /seek
            env_log = os.environ.get("APMLOG_TEST_BIN", "").strip()
            real_log = Path(env_log) if env_log else None
            if real_log is not None and real_log.is_file():
                op = _run_in_thread_while_pumping(
                    lambda: rpc_mod.rpc_request("POST", "/open", {"path": str(real_log), "wait": True})
                )
                self.assertTrue(op["ok"])
                pr = _run_in_thread_while_pumping(
                    lambda: rpc_mod.rpc_request("GET", "/log/params?prefix=BATT")
                )
                self.assertTrue(pr["ok"])
                self.assertGreater(pr["count"], 0)
        finally:
            win.close()
            APP.processEvents()
        # 关闭主窗后 rpc.json 必须自动清理
        self.assertFalse(self._info_file.is_file())

    def test_offline_cli_json_and_params(self) -> None:
        env_log = os.environ.get("APMLOG_TEST_BIN", "").strip()
        real_log = Path(env_log) if env_log else None
        if real_log is None or not real_log.is_file():
            self.skipTest("未配置 APMLOG_TEST_BIN 测试日志")

        def _run_cli(argv: list[str]) -> dict:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_mod.main(["--quiet"] + argv)
            self.assertEqual(rc, 0, f"CLI 失败: {argv}")
            return json.loads(buf.getvalue())

        pr = _run_cli(["params", str(real_log), "--prefix", "BATT", "--json"])
        self.assertGreater(pr["count"], 0)
        self.assertIn("BATT_LOW_VOLT", pr["params"])

        ch = _run_cli(["channels", str(real_log), "--type", "BAT", "--json"])
        self.assertGreater(ch["count"], 0)

        ev = _run_cli(["events", str(real_log), "--kinds", "EV", "--json"])
        self.assertGreater(ev["count"], 0)

        tr = _run_cli(["track", str(real_log), "--json"])
        self.assertGreater(tr["points"], 10)

        al = _run_cli(["alerts", str(real_log), "--json"])
        self.assertIn("alerts", al)


if __name__ == "__main__":
    unittest.main(verbosity=2)
