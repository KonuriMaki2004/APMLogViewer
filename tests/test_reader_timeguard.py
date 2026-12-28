# -*- coding: utf-8 -*-
"""reader.py 损坏 TimeUS 帧过滤与真/假重启分段保护回归测试。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from apmlog.core import reader as rd
from apmlog.core.store import LogStore


class _FakeFmt:
    def __init__(self, cols: list[str]) -> None:
        self.columns = cols
        self.msg_types = [float for _ in cols]
        self.format = ["f" for _ in cols]
        self.msg_mults = [None for _ in cols]
        self.colhash = {c: i for i, c in enumerate(cols)}


class _FakeMsg:
    def __init__(self, mtype: str, time_us: int, val: float = 1.0) -> None:
        self._mtype = mtype
        self.fmt = _FakeFmt(["TimeUS", "Roll"])
        self._elements = [time_us, val]
        self._apply_multiplier = True

    def get_type(self) -> str:
        return self._mtype

    def to_dict(self) -> dict:
        return {"mavpackettype": self._mtype, "TimeUS": self._elements[0], "Roll": self._elements[1]}


class _FakeDFReader:
    def __init__(self, msgs: list[_FakeMsg]) -> None:
        self._it = iter(msgs)
        self.offset = 0

    def recv_msg(self):
        self.offset += 32
        return next(self._it, None)

    def close(self) -> None:
        pass


def _build_from_msgs(tmp_path: Path, msgs: list[_FakeMsg], monkeypatch) -> tuple[dict, LogStore]:
    fake_bin = tmp_path / "sample.bin"
    fake_bin.write_bytes(b"\xa3\x95" * 64)
    monkeypatch.setenv("APMLOG_CACHE", str(tmp_path / "cache"))
    with mock.patch("pymavlink.DFReader.DFReader_binary", return_value=_FakeDFReader(msgs)):
        idx = rd.build(fake_bin, force=True)
    st = LogStore.open(fake_bin)
    return idx, st


def test_huge_corrupted_timeus_does_not_shift_timeline(tmp_path: Path, monkeypatch) -> None:
    """复现 2026-12-21 14-53-07.bin：单帧 10^18 us 坏帧不得拉爆总时长或触发假重启。"""
    msgs = [
        _FakeMsg("ATT", 100_000_000, 1.0),
        _FakeMsg("ATT", 100_100_000, 2.0),
        _FakeMsg("ATT", 1_044_764_744_810_066_102, 999.0),  # 坏帧
        _FakeMsg("ATT", 100_200_000, 3.0),
        _FakeMsg("ATT", 100_300_000, 4.0),
    ]
    idx, st = _build_from_msgs(tmp_path, msgs, monkeypatch)
    assert idx["n_bad_ts"] == 1
    assert len(idx["segments"]) == 1
    assert st.stats.t_start == 100.0
    assert abs(st.stats.t_end - 100.3) < 1e-3
    assert abs(st.stats.duration - 0.3) < 1e-3
    assert any("时间戳异常损坏帧" in w for w in st.stats.warnings)


def test_in_range_single_forward_and_backward_glitches_dropped(tmp_path: Path, monkeypatch) -> None:
    """合法量级内的单帧前跳（+10000s）与单帧回退（10s）均应被滤除，不得产生假分段。"""
    msgs = [
        _FakeMsg("ATT", 2000_000_000, 1.0),
        _FakeMsg("ATT", 2000_100_000, 2.0),
        _FakeMsg("ATT", 12000_000_000, 888.0),  # 范围合法但单帧前跳 10000s
        _FakeMsg("ATT", 2000_200_000, 3.0),
        _FakeMsg("ATT", 10_000_000, 777.0),     # 单帧回退至 10s
        _FakeMsg("ATT", 2000_300_000, 4.0),
        _FakeMsg("ATT", 2000_400_000, 5.0),
    ]
    idx, st = _build_from_msgs(tmp_path, msgs, monkeypatch)
    assert idx["n_bad_ts"] == 2
    assert len(idx["segments"]) == 1
    assert abs(st.stats.t_end - 2000.4) < 1e-3
    assert abs(st.stats.duration - 0.4) < 1e-3


def test_real_reboot_still_splits_segment(tmp_path: Path, monkeypatch) -> None:
    """真实重启（连续 >=3 帧回到 1.0s, 1.1s, 1.2s）仍应正确开新段并保持 tc 连续。"""
    msgs = [
        _FakeMsg("ATT", 500_000_000, 1.0),
        _FakeMsg("ATT", 500_100_000, 2.0),
        _FakeMsg("ATT", 1_000_000, 3.0),
        _FakeMsg("ATT", 1_100_000, 4.0),
        _FakeMsg("ATT", 1_200_000, 5.0),
        _FakeMsg("ATT", 1_300_000, 6.0),
    ]
    idx, st = _build_from_msgs(tmp_path, msgs, monkeypatch)
    assert idx["n_bad_ts"] == 0
    assert len(idx["segments"]) == 2
    # 第二段首帧 tc = 500.1 + 0.001 + 1.0 = 501.101，末帧 501.401
    assert abs(st.stats.t_end - 501.401) < 1e-3
