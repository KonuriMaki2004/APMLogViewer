# -*- coding: utf-8 -*-
"""APMLogViewer 独立控制台 CLI 入口（编译为 apmlog-cli.exe，与 APMLogViewer.exe 共享 _internal）。

相比窗口子系统的 ``APMLogViewer.exe``，独立控制台可执行文件在 Windows 管道、
PowerShell 与 AI Agent 子进程调用下可同步阻塞、可靠返回退出码与 UTF-8 JSON 输出。
"""
from __future__ import annotations

import sys


def main() -> int:
    from apmlog.cli import main as cli_main
    return int(cli_main(sys.argv[1:]) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
