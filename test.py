#!/usr/bin/env python
"""bili-live-ai-summary 监控对接冒烟测试（Python 版，Windows / Linux 通用）。

与 test_monitor.sh 等价，但只用标准库（urllib），不依赖 curl / bash：

    python test.py                # 跑一次完整流程
    python test.py                # 再跑一次可验证去重（应秒级完成 + transcript_cached）
    B2T_PORT=8080 python test.py  # 换端口
    B2T_REUSE_CACHE=0 python test.py  # 强制全流程重跑（不走缓存）

行为：
  1) 探测 /health，服务没跑就自己后台拉起（带 B2T_DING_PUSH=0，不发钉钉），退出时自动关掉
  2) POST 一条监控载荷（不传 time，从标题解析发布时刻）
  3) 每 5 秒轮询任务进度，状态/百分比变化才打印
  4) completed 列出最新海报与公网地址；failed 打印 error_message 并以退出码 1 结束
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# 默认连本机；容器未发布端口时可指向容器 IP：
#   B2T_TEST_HOST=172.17.0.2 python test.py
HOST = os.getenv("B2T_TEST_HOST", "").strip() or "127.0.0.1"
PORT = int(os.getenv("B2T_PORT", "7070"))
BASE = f"http://{HOST}:{PORT}"
LOG_PATH = Path(os.getenv("B2T_TEST_LOG", "/tmp/b2t-test-server.log"))

# 监控程序实际会发的载荷（title 里最后一段即发布时间）
PAYLOAD = {
    "link": "https://www.bilibili.com/video/BV1QQ4y1X7Ao",
    "title": "【直播回放】莫大韭菜实盘验证 2021年06月12日20点场",
    "upName": "莫大韭菜",
    "mid": "517323457",
    "bvid": "BV1QQ4y1X7Ao",
}

# 充电专属 / 大会员视频需要登录 Cookie：
#   B2T_COOKIE="SESSDATA=xxx; bili_jct=yyy" python test.py
COOKIE = os.getenv("B2T_COOKIE", "").strip()
if COOKIE:
    PAYLOAD["biliCookie"] = COOKIE

POLL_INTERVAL = 5


def _get(path: str, timeout: float = 10.0) -> dict | None:
    """GET 一个接口，返回解析后的 JSON；失败返回 None。"""
    try:
        with urllib.request.urlopen(f"{BASE}{path}", timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _post(path: str, payload: dict, timeout: float = 30.0) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"{BASE}{path}", data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _health_ok() -> bool:
    return _get("/health", timeout=3.0) is not None


def _start_server() -> subprocess.Popen:
    """后台拉起服务（独立进程组，便于整组回收），带 B2T_DING_PUSH=0。"""
    env = dict(os.environ, B2T_DING_PUSH="0")
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    log = LOG_PATH.open("wb")
    kwargs: dict = {
        "cwd": str(ROOT),
        "env": env,
        "stdout": log,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True  # 等价 setsid，杀进程组用
    else:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return subprocess.Popen(
        [sys.executable, "main.py", "ui", "--host", HOST, "--port", str(PORT)],
        **kwargs,
    )


def _stop_server(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            proc.terminate()
        proc.wait(timeout=10)
    except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except OSError:
            pass


def _ensure_server() -> subprocess.Popen | None:
    """返回自己拉起的进程（复用已有服务时返回 None）。"""
    if _health_ok():
        print(f"[test] 复用已运行的服务 {BASE}（钉钉推送取决于该服务的启动参数）")
        return None

    print(f"[test] 服务未运行，后台启动 B2T_DING_PUSH=0（日志 {LOG_PATH}）...")
    proc = _start_server()
    for _ in range(60):
        if _health_ok():
            print(f"[test] 服务已启动（PID {proc.pid}，脚本退出时自动关闭）")
            return proc
        time.sleep(1)

    print("[test] ❌ 服务启动失败，最近日志：")
    try:
        lines = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
        print("\n".join(lines))
    except OSError:
        pass
    _stop_server(proc)
    sys.exit(1)


def _print_result(body: dict) -> None:
    insights = ROOT / ".b2t" / "insights"
    pngs = sorted(insights.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True) if insights.is_dir() else []
    print("[test] ✅ 转写完成，最新产物：")
    for path in pngs[:5]:
        print(f"        {path.name}")
    if pngs:
        try:
            cfg = json.loads((ROOT / ".b2t" / "config.json").read_text(encoding="utf-8"))
            base_url = str((cfg.get("insight") or {}).get("image_public_url") or "").rstrip("/")
        except (OSError, ValueError):
            base_url = ""
        print(f"[test] 海报公网地址: {base_url}/{pngs[0].name}" if base_url else f"[test] 海报本地路径: {pngs[0]}")
    print("[test] 本次 B2T_DING_PUSH=0，未推送钉钉")
    print("[test] 提示：再跑一次 python test.py 可验证去重（应秒级完成并显示 transcript_cached）")


def main() -> int:
    proc = _ensure_server()
    try:
        print("[test] 提交转写任务...")
        try:
            resp = _post("/api/tasks/transcribe", PAYLOAD)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"[test] ❌ 提交失败：{exc}（服务是否在跑？检查 {BASE}/health）")
            return 1
        task_id = resp.get("task_id")
        if not task_id:
            print(f"[test] ❌ 提交响应异常：{resp}")
            return 1
        print(f"[test] task_id = {task_id}")

        last = ""
        while True:
            body = _get(f"/api/tasks/{task_id}")
            if body is None:
                print("[test] ⚠️ 查询任务状态失败，稍后重试...")
                time.sleep(POLL_INTERVAL)
                continue
            status = str(body.get("status", ""))
            stage = str(body.get("current_stage", ""))
            pct = int(float(body.get("progress_percent") or 0) * 100)
            msg = str(body.get("current_message", ""))
            if f"{pct}|{stage}" != last:
                print(f"[test] {status:<10} {stage:<18} {pct:3d}%  {msg}")
                last = f"{pct}|{stage}"

            if status == "completed":
                _print_result(body)
                return 0
            if status == "failed":
                print(f"[test] ❌ 任务失败: {body.get('error_message', '')}")
                return 1
            time.sleep(POLL_INTERVAL)
    finally:
        if proc is not None:
            _stop_server(proc)
            print("[test] 已关闭测试启动的服务")


if __name__ == "__main__":
    raise SystemExit(main())
