"""monitor.py 的配置读取：UP 列表来自 .b2t/conf.py 的 up_list，不再来自 config.json。

monitor.py 在仓库根目录（不在 b2t 包里），按路径加载。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_monitor() -> ModuleType:
    spec = importlib.util.spec_from_file_location("b2t_monitor_under_test", ROOT / "monitor.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def monitor() -> ModuleType:
    return _load_monitor()


CONF = """
up_list = [
    {"id": "0", "name": "莫大韭菜", "mid": 525121722, "current_mid": 475429635,
     "series_id": 2825125, "upName": "莫大韭菜", "keys": ["ding_key_debug"]},
    {"id": "1", "name": "笨笨的韭菜", "mid": "11473291", "current_mid": "475429635",
     "series_id": "4447627", "keys": ["ding_key_debug", "ding_key_all"]},
    {"id": "2", "name": "缺 series_id 的", "mid": "42"},
]

ding_key_list = []
error_key = ""
"""


def test_load_ups_from_conf_normalizes_types(monitor: ModuleType, tmp_path: Path) -> None:
    """int 写的 mid/series_id 要统一成字符串，否则 state 的 key 会对不上。"""
    conf = tmp_path / "conf.py"
    conf.write_text(CONF, encoding="utf-8")

    ups = monitor.load_ups_from_conf(conf)

    # 缺 series_id 的条目被丢掉
    assert len(ups) == 2
    first, second = ups
    assert first["mid"] == "525121722" and first["series_id"] == "2825125"
    assert first["current_mid"] == "475429635"
    assert first["upName"] == "莫大韭菜"
    assert first["keys"] == ["ding_key_debug"]
    assert second["mid"] == "11473291"
    assert second["keys"] == ["ding_key_debug", "ding_key_all"]


def test_load_ups_from_conf_falls_back_to_name(monitor: ModuleType, tmp_path: Path) -> None:
    """没有 upName 时用 name，再缺用 mid 兜底。"""
    conf = tmp_path / "conf.py"
    conf.write_text(
        'up_list = [{"mid": 7, "series_id": 9, "name": "只有name"},'
        ' {"mid": 8, "series_id": 10}]\n',
        encoding="utf-8",
    )
    ups = monitor.load_ups_from_conf(conf)
    assert ups[0]["upName"] == "只有name"
    assert ups[1]["upName"] == "8"


def test_load_ups_from_conf_requires_up_list(monitor: ModuleType, tmp_path: Path) -> None:
    conf = tmp_path / "conf.py"
    conf.write_text("ding_key_list = []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="up_list"):
        monitor.load_ups_from_conf(conf)


def test_load_ups_from_conf_missing_file(monitor: ModuleType, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        monitor.load_ups_from_conf(tmp_path / "nope.py")


def test_load_base_url_from_config(monitor: ModuleType, tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps({"insight": {"bili_video_base_url": "https://www.bilibili.com/video"}}),
        encoding="utf-8",
    )
    # 结尾自动补斜杠，方便直接拼 bvid
    assert monitor.load_base_url(cfg) == "https://www.bilibili.com/video/"


def test_load_base_url_default_when_absent(monitor: ModuleType, tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"insight": {}}), encoding="utf-8")
    assert monitor.load_base_url(cfg) == monitor.DEFAULT_BASE_URL
