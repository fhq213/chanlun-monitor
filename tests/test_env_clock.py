"""R81：环境挂起检测（wall − monotonic 推进差）与 resume 标记。"""
from __future__ import annotations

import json

import env_clock


def test_suspend_gap_math():
    # wall 走了 100s、monotonic 只走 10s ⇒ 挂起 90s
    assert env_clock.suspend_gap(1000.0, 50.0, 1100.0, 60.0) == 90.0
    # 正常推进（无挂起）
    assert env_clock.suspend_gap(1000.0, 50.0, 1010.0, 60.0) == 0.0
    # 首轮无历史采样
    assert env_clock.suspend_gap(None, None, 1010.0, 60.0) == 0.0
    # 时钟回拨也不返回负数
    assert env_clock.suspend_gap(1000.0, 50.0, 900.0, 60.0) == 0.0


def test_detect_suspend_persists_and_reports(tmp_path, monkeypatch):
    monkeypatch.setattr(env_clock, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(env_clock, "_clock_path",
                        lambda name: tmp_path / f"{name}_clock.json")
    # 第一次：无历史 ⇒ 0，并写入采样
    assert env_clock.detect_suspend("t") == 0.0
    path = tmp_path / "t_clock.json"
    assert path.exists()
    # 伪造「wall 前进 600s、mono 只前进 5s」的采样 ⇒ 挂起 595s
    data = json.loads(path.read_text())
    import time as _t
    data["wall"] = _t.time() - 600
    data["mono"] = _t.monotonic() - 5
    path.write_text(json.dumps(data))
    gap = env_clock.detect_suspend("t")
    assert 580 <= gap <= 620, gap


def test_resume_mark_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(env_clock, "RESUME_MARK", tmp_path / "resume.mark")
    monkeypatch.setattr(env_clock, "RUNTIME_DIR", tmp_path)
    assert env_clock.read_resume_mark() is None
    env_clock.write_resume_mark(123.0, "watchdog")
    mark = env_clock.read_resume_mark()
    assert mark and mark["gap"] == 123.0 and mark["source"] == "watchdog"
    env_clock.clear_resume_mark()
    assert env_clock.read_resume_mark() is None


def test_record_suspend_event_appends_jsonl(tmp_path, monkeypatch):
    monkeypatch.setattr(env_clock, "RUNTIME_DIR", tmp_path)
    env_clock.record_suspend_event(42.0, "watchdog")
    lines = (tmp_path / "suspend_events.jsonl").read_text().strip().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["gap_seconds"] == 42.0 and rec["source"] == "watchdog"


def test_reboot_and_absurd_gap_are_ignored():
    """R84：monotonic 重置（设备重启）或时间被改，不得报成「挂起 6 天」。"""
    # monotonic 归零（重启）：now_mono < prev_mono ⇒ 0
    assert env_clock.suspend_gap(1000.0, 500.0, 2000.0, 5.0) == 0.0
    # 算出 6 天级 gap（改系统时间）⇒ 视为异常，返回 0
    huge = env_clock.suspend_gap(1000.0, 50.0, 1000.0 + 520920, 55.0)
    assert huge == 0.0
    # 正常夜间挂起 5 小时仍要能识别
    assert env_clock.suspend_gap(1000.0, 50.0, 1000.0 + 18000, 60.0) == 17990.0
