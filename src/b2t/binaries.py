"""外部可执行文件（ffmpeg / ffprobe）定位。

查找顺序：
1. 环境变量覆盖（B2T_FFMPEG / B2T_FFPROBE，或 B2T_BIN_DIR 目录）
2. 系统 PATH
3. 项目自带 bin/ 目录（便于免安装分发包，无需改 PATH）
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

# src/b2t/binaries.py -> 项目根目录
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _candidate_dirs() -> list[Path]:
    dirs: list[Path] = []
    bin_dir = os.getenv("B2T_BIN_DIR")
    if bin_dir:
        dirs.append(Path(bin_dir).expanduser())
    dirs.extend(
        [
            PROJECT_ROOT / "bin",
            PROJECT_ROOT,
            Path.cwd() / "bin",
            Path.cwd(),
            Path(sys.executable).parent,
        ]
    )
    return dirs


def find_binary(name: str) -> str | None:
    """按「环境变量 → PATH → 项目目录」的顺序查找可执行文件。"""
    override = os.getenv(f"B2T_{name.upper()}")
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file():
            return str(candidate)

    found = shutil.which(name)
    if found:
        return found

    suffixes = (".exe", ".cmd", ".bat", "") if os.name == "nt" else ("",)
    for directory in _candidate_dirs():
        for suffix in suffixes:
            candidate = directory / f"{name}{suffix}"
            if candidate.is_file():
                return str(candidate)
    return None


def find_ffmpeg() -> str | None:
    return find_binary("ffmpeg")


def find_ffprobe() -> str | None:
    return find_binary("ffprobe")
