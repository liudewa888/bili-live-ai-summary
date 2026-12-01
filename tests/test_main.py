import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main import _startup_mode


def test_startup_mode_linux_bare_invocation_starts_server() -> None:
    """Linux 上无参数启动 → 直接拉起 Web 服务。"""
    assert _startup_mode(["main.py"], "linux") == "server"


def test_startup_mode_with_args_goes_to_cli() -> None:
    assert _startup_mode(["main.py", "ui", "--port", "8080"], "linux") == "cli"
    assert _startup_mode(["main.py", "insight", "x.txt"], "linux") == "cli"


def test_startup_mode_windows_keeps_cli() -> None:
    assert _startup_mode(["main.py"], "win32") == "cli"
