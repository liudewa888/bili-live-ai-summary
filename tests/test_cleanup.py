from __future__ import annotations

import os
import time
from pathlib import Path

from b2t.cleanup import cleanup_media
from b2t.config import Settings


def _make_old_file(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(b"x")
    old = time.time() - 40 * 86400  # 40 天前
    os.utime(path, (old, old))
    return path


def test_cleanup_media_removes_only_expired_files(tmp_path: Path) -> None:
    settings = Settings.from_workspace(tmp_path / ".b2t")
    settings.ensure_directories()

    old_m4a = _make_old_file(settings.downloads_dir, "BV1old.m4a")
    old_wav = _make_old_file(settings.audio_dir, "旧视频.wav")
    fresh_m4a = settings.downloads_dir / "BV1new.m4a"
    fresh_m4a.write_bytes(b"x")  # 刚下载，mtime 是现在
    outside = _make_old_file(settings.transcripts_dir, "keep.txt")  # 转写稿目录不受影响

    removed = cleanup_media(settings, retention_days=30)

    assert old_m4a in removed and old_wav in removed
    assert not old_m4a.exists() and not old_wav.exists()
    assert fresh_m4a.exists()
    assert outside.exists()


def test_cleanup_media_disabled_when_retention_zero(tmp_path: Path) -> None:
    settings = Settings.from_workspace(tmp_path / ".b2t")
    settings.ensure_directories()
    old = _make_old_file(settings.downloads_dir, "BV1old.m4a")

    assert cleanup_media(settings, retention_days=0) == []
    assert old.exists()
