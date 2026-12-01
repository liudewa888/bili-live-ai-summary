"""发布日期解析与展示文案。

监控程序不一定再传 time（发布日期），但标题格式是固定的：
    【直播回放】聊聊天 2026年10月27日22点场
标题里最后一个日期时间就是发布时刻，这里统一把「字符串 / 标题」解析成 datetime，
再格式化回海报用的中文文案（2026年10月27日22点场）。
"""

from __future__ import annotations

import re
from datetime import datetime

# 匹配 2026年10月27日22点场 / 2026-10-27 22:00 / 2026/10/27 等写法
_DATE_TIME_RE = re.compile(
    r"(?P<year>\d{4})\s*[年/\-.]\s*(?P<month>\d{1,2})\s*[月/\-.]\s*(?P<day>\d{1,2})\s*日?"
    r"(?:\s*(?P<hour>\d{1,2})\s*(?:[点时]|:)\s*(?P<minute>\d{1,2})?\s*分?)?"
)

_SIMPLE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M")

# 直播回放标题标记：这类标题最后一段固定是发布时间
LIVE_REPLAY_MARK = "【直播回放】"


def is_live_replay(title: str) -> bool:
    """标题是否为直播回放（这类标题才从标题里截取发布时间）。"""
    return LIVE_REPLAY_MARK in (title or "")


def parse_publish_datetime(value: str) -> datetime | None:
    """从日期字符串或整条标题里解析发布时刻；解析不出来返回 None。

    标题里可能出现多个日期，取**最后一个**（格式约定：最后一段就是发布时间）。
    """
    text = (value or "").strip()
    if not text:
        return None
    for fmt in _SIMPLE_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass

    matches = list(_DATE_TIME_RE.finditer(text))
    if not matches:
        return None
    last = matches[-1]
    try:
        return datetime(
            int(last.group("year")),
            int(last.group("month")),
            int(last.group("day")),
            int(last.group("hour") or 0),
            int(last.group("minute") or 0),
        )
    except ValueError:
        return None


def format_publish_label(stamp: datetime) -> str:
    """海报/标题里的发布时刻文案：2026年10月27日22点场（有分钟则 22点30分场）。"""
    if stamp.minute:
        return f"{stamp.year}年{stamp.month}月{stamp.day}日{stamp.hour}点{stamp.minute:02d}分场"
    return f"{stamp.year}年{stamp.month}月{stamp.day}日{stamp.hour}点场"
