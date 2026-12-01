from pathlib import Path
import os
import shutil
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _maybe_reexec_under_uv(missing: str) -> None:
    """裸 python 缺依赖时，若系统装了 uv 且项目有 uv.lock，自动用 uv 环境重启。

    通过 B2T_UV_REEXEC 守卫防止无限递归；uv 不可用或同步失败则返回（走后续报错提示）。
    """
    if os.getenv("B2T_UV_REEXEC") == "1":
        return
    uv_path = shutil.which("uv")
    if not uv_path or not (ROOT / "uv.lock").is_file():
        return
    import subprocess

    env = {**os.environ, "B2T_UV_REEXEC": "1"}
    print(f"Missing dependency '{missing}'; retrying inside uv environment ...")
    try:
        result = subprocess.run([uv_path, "sync", "--quiet"], cwd=ROOT, env=env)
    except OSError:
        return
    if result.returncode != 0:
        return
    try:
        os.execve(uv_path, [uv_path, "run", "python", str(Path(__file__).resolve()), *sys.argv[1:]], env)
    except OSError:
        return


try:
    from b2t.cli import _run_server, main
except ModuleNotFoundError as exc:
    missing = exc.name or "dependency"
    _maybe_reexec_under_uv(missing)  # 依赖缺失时尝试用 uv 环境重启自己
    from b2t.i18n import dependency_sync_guidance

    def main() -> None:  # type: ignore[misc]
        raise SystemExit(
            f"Missing dependency '{missing}'. {dependency_sync_guidance('en-US')}"
        )

    _run_server = None  # type: ignore[assignment]


def _startup_mode(argv: list[str], platform: str) -> str:
    """决定启动方式：带参数走 CLI；Linux 裸启动直接拉起 Web 服务；其余走 CLI。

    B2T_MODE=server / B2T_MODE=cli 可强制指定（Windows 上跑服务、或反过来）。
    """
    forced = os.getenv("B2T_MODE", "").strip().lower()
    if forced in {"server", "cli"} and len(argv) <= 1:
        return forced
    if len(argv) > 1:
        return "cli"
    if platform.startswith("linux"):
        return "server"
    return "cli"


# --------------------------------------------------------------------- 监控入口
def _monitor_script() -> Path:
    """监控脚本位置：优先仓库根 monitor.py，兼容旧部署的 .b2t/monitor.py。"""
    for candidate in (ROOT / "monitor.py", ROOT / ".b2t" / "monitor.py"):
        if candidate.is_file():
            return candidate
    return ROOT / "monitor.py"


MONITOR_SCRIPT = _monitor_script()
MONITOR_LOG = ROOT / ".b2t" / "monitor.log"


def _flag(name: str, default: bool = True) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off"}


def _load_monitor():
    """按文件路径加载 monitor.py。

    它是独立脚本、不是 b2t 包的模块，所以用 importlib 按路径加载，不能 import。
    运行时产物（配置/状态/日志/锁）统一落在 .b2t/ 下，脚本本身在仓库根。
    """
    if not MONITOR_SCRIPT.is_file():
        return None
    import importlib.util

    spec = importlib.util.spec_from_file_location("b2t_monitor", MONITOR_SCRIPT)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules["b2t_monitor"] = module
    spec.loader.exec_module(module)
    return module


def run_monitor_cli(argv: list[str]) -> int:
    """单独跑监控：python main.py monitor [--once|--init|--dry-run ...]"""
    module = _load_monitor()
    if module is None:
        print(f"找不到监控脚本：{MONITOR_SCRIPT}（应在仓库根目录，随 git 一起下发）")
        return 2
    return int(module.main(argv) or 0)


def _start_monitor(interval: int, delay: int) -> threading.Thread | None:
    """后台线程常驻监控。B2T_MONITOR=0 可关闭。

    用线程而不是子进程：容器里只跑一个进程，日志集中，退出时一起结束。
    监控脚本自己带文件锁，所以再叠加 cron 也不会重复提交。
    """
    module = _load_monitor()
    if module is None:
        print(f"[monitor] 未找到 {MONITOR_SCRIPT}，跳过自动监控", flush=True)
        return None

    def _worker() -> None:
        # 等 uvicorn 把 7070 监听起来，否则第一轮探活必然失败
        if delay > 0:
            time.sleep(delay)
        while True:
            try:
                code = int(module.main(["--interval", str(interval)]) or 0)
                if code == 0:
                    return  # 正常退出（收到信号）
                # 1 = 已有其它 monitor 进程持锁；2 = 配置/服务不可用
                print(f"[monitor] 退出码 {code}，{interval}s 后重试", flush=True)
            except Exception as exc:  # noqa: BLE001 - 后台线程不能把主服务带崩
                print(f"[monitor] 运行异常：{type(exc).__name__}: {exc}，{interval}s 后重试", flush=True)
            time.sleep(interval)

    thread = threading.Thread(target=_worker, name="b2t-monitor", daemon=True)
    thread.start()
    print(f"[monitor] 已启动：每 {interval}s 轮询一次（B2T_MONITOR=0 可关闭）", flush=True)
    print(f"[monitor] 日志：{MONITOR_LOG}（docker logs 里也有）", flush=True)
    return thread


def _start_server() -> None:
    """Linux 默认启动 Web 服务（等价 start_web.bat）。

    监听地址/端口可用环境变量覆盖：B2T_HOST（默认 0.0.0.0）、B2T_PORT（默认 7070）。
    启动后自动拉起仓库根 monitor.py 轮询监控，可用 B2T_MONITOR=0 关闭。
    """
    assert _run_server is not None
    host = os.getenv("B2T_HOST", "0.0.0.0").strip() or "0.0.0.0"
    port = int(os.getenv("B2T_PORT", "7070"))

    if _flag("B2T_MONITOR", default=True):
        interval = int(os.getenv("B2T_MONITOR_INTERVAL", "300"))
        delay = int(os.getenv("B2T_MONITOR_DELAY", "10"))
        _start_monitor(max(30, interval), max(0, delay))
    else:
        print("[monitor] B2T_MONITOR=0，不启动轮询监控", flush=True)

    print(f"Starting bili-live-ai-summary web UI at http://{host}:{port}")
    _run_server(host=host, port=port, provider=None, model=None, workspace=None)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "monitor":
        raise SystemExit(run_monitor_cli(sys.argv[2:]))
    mode = _startup_mode(sys.argv, sys.platform)
    if mode == "server":
        _start_server()
    else:
        main()
