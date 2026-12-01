from __future__ import annotations

from datetime import datetime

from b2t.insight import build_meta_lines
from b2t.publish import format_publish_label, parse_publish_datetime

LIVE_TITLE = "【直播回放】聊聊天 2026年10月27日22点场"


def test_parse_publish_datetime_from_fixed_title_format() -> None:
    stamp = parse_publish_datetime(LIVE_TITLE)
    assert stamp == datetime(2026, 10, 27, 22, 0)


def test_parse_publish_datetime_accepts_plain_and_iso() -> None:
    assert parse_publish_datetime("2026-10-27") == datetime(2026, 10, 27)
    assert parse_publish_datetime("2026-10-27 22:00:00") == datetime(2026, 10, 27, 22, 0)
    assert parse_publish_datetime("2026-10-27T22:00:00") == datetime(2026, 10, 27, 22, 0)
    assert parse_publish_datetime("") is None
    assert parse_publish_datetime("没有日期") is None


def test_parse_publish_datetime_takes_last_date_in_text() -> None:
    """标题里出现多个日期时取最后一个（约定：最后一段就是发布时间）。"""
    title = "10月26日复盘 2026年10月27日22点场"
    assert parse_publish_datetime(title) == datetime(2026, 10, 27, 22, 0)


def test_format_publish_label() -> None:
    assert format_publish_label(datetime(2026, 10, 27, 22, 0)) == "2026年10月27日22点场"
    assert format_publish_label(datetime(2026, 10, 27, 22, 30)) == "2026年10月27日22点30分场"


def test_build_meta_lines_uses_publish_label_and_weekday() -> None:
    lines = build_meta_lines("直播回放-20261027-220000", "", "deepseek-flash", publish_time="2026-10-27T22:00:00")
    assert lines == ["2026年10月27日22点场", "周二", "deepseek-flash"]


def test_build_meta_lines_falls_back_to_plain_date() -> None:
    """没有发布时刻时保持旧行为：2026-10-27 + 周几。"""
    assert build_meta_lines("demo-20261027-120303", "", "") == ["2026-10-27", "周二"]
