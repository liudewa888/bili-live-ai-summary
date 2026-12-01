"""中间产物清理：downloads（m4a）与 audio（wav）按保留天数清理。

这两个目录只是转写流水线的中间产物（转写稿/报告/海报不受影响），
长期运行会无限膨胀。服务每次启动时按 media_retention_days 清理一次，
设为 0 表示禁用自动清理。
"""

from __future__ import annotations

import time
from pathlib import Path

from b2t.config import Settings

MEDIA_DIRS = ("downloads_dir", "audio_dir")


def cleanup_media(settings: Settings, retention_days: int, *, now: float | None = None) -> list[Path]:
    """删除 downloads/audio 目录里修改时间早于保留期的文件，返回已删除的路径。

    retention_days <= 0 时不做任何清理。
    """
    if retention_days <= 0:
        return []
    cutoff = (now if now is not None else time.time()) - retention_days * 86400
    removed: list[Path] = []
    for attr in MEDIA_DIRS:
        directory: Path = getattr(settings, attr)
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if not path.is_file():
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                try:
                    path.unlink()
                except OSError:
                    continue  # 被占用/权限不足：留给下次启动再清
                removed.append(path)
    return removed
