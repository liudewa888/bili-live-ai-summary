#!/usr/bin/env python3
"""轮询 B 站 UP 合集，发现符合条件的新视频后提交给 bili-live-ai-summary 转写服务。

脚本放在仓库根目录（随 git 下发），运行时产物仍留在 .b2t/：
    .b2t/conf.py             UP 列表 up_list（本脚本只读，与钉钉推送共用）
    .b2t/config.json         链接前缀 bili_video_base_url（本脚本只读）
    .b2t/monitor_state.json  去重状态
    .b2t/monitor.log         日志
    .b2t/monitor.lock        单实例锁
    .b2t/cookies.txt         Cookie

up_list 每项需要：mid / series_id（必填）、current_mid / upName（可选）、
keys（钉钉机器人分组，对应 conf.py 里 ding_key_list 的 ups；缺省则不推送）。

判定流程（每个 UP 独立）：
    1. 拉合集最新列表，记录「最新一条」的 bvid 到 monitor_state.json
    2. 下一轮若最新 bvid 变了，说明有新增
    3. 新增的还要同时满足两个条件才提交：
         duration  < --max-duration   （默认 7200 秒，排除超长直播）
         pubdate   距今 < --max-age-hours（默认 12 小时，排除久远积压）
    4. 全部满足才 POST 到 {server}/api/tasks/transcribe

常用用法：
    python monitor.py --init              # 首次运行：只记基线，不提交
    python monitor.py --once              # 跑一轮，适合丢给 cron
    python monitor.py                     # 常驻，默认每 5 分钟一轮
    python monitor.py --once --dry-run    # 只看会提交什么，不改任何状态

也可以从 main.py 入口调用（Web 服务启动时会自动拉起本脚本）：
    python main.py monitor --once --dry-run    # 参数原样透传
    B2T_MONITOR=0 python main.py               # 只起服务，不跑监控

本脚本用标准库实现，不依赖项目包，可直接在宿主机跑（要求 Python 3.8+）。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent       # 代码目录（本脚本所在，即仓库根）
RUNTIME = ROOT / ".b2t"                      # 运行时目录：配置/状态/日志/锁/cookie

headers_bili = {
    'Accept': 'application/json, text/plain, */*',
    'Connection': 'keep-alive',
    'Cookie': '',      # 运行时由 apply_cookie() 填入，见 load_cookie()
    'Host': 'api.bilibili.com',
    'Origin': 'https://space.bilibili.com',
    'Referer': 'https://space.bilibili.com/',
    'sec-ch-ua': '"Microsoft Edge";v="113", "Chromium";v="113", "Not-A.Brand";v="24"',
    'sec-ch-ua-mobile': '?0',
    'sec-ch-ua-platform': '"Windows"',
    'Sec-Fetch-Dest': 'empty',
    'Sec-Fetch-Mode': 'cors',
    'Sec-Fetch-Site': 'same-site',
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/113.0.0.0 Safari/537.36 Edg/113.0.1774.57'
}

BILI_API = "https://api.bilibili.com"
DEFAULT_SERVER = "http://127.0.0.1:7070"
DEFAULT_BASE_URL = "https://www.bilibili.com/video/"
DEFAULT_INTERVAL = 300          # 5 分钟
DEFAULT_MAX_DURATION = 7200     # 2 小时
DEFAULT_MAX_AGE_HOURS = 12.0
STATE_VERSION = 2
MAX_FAILED = 3                  # 同一条连续提交失败这么多次就放弃
SEEN_KEEP = 200                 # seen 兜底列表最多保留多少条
CST = timezone(timedelta(hours=8))


class Log:
    """带时间戳的日志：始终输出到控制台（容器里就是 docker logs），可选同时落文件。"""

    def __init__(self, path: Path | None = None, max_bytes: int = 5 * 1024 * 1024) -> None:
        self._fh = None
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        # 超过上限就轮转成 xxx.log.1（只留一份历史），避免长期跑把磁盘写满
        try:
            if max_bytes > 0 and path.exists() and path.stat().st_size >= max_bytes:
                rotated = path.with_name(path.name + ".1")
                if rotated.exists():
                    rotated.unlink()
                path.replace(rotated)
        except OSError:
            pass
        self._fh = open(path, "a", encoding="utf-8")

    def __call__(self, message: str, level: str = "INFO") -> None:
        stamp = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{stamp}] {level:<5} {message}"
        print(line, flush=True)
        if self._fh is not None:
            self._fh.write(line + "\n")
            self._fh.flush()

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def fmt_ts(ts: Any) -> str:
    if not isinstance(ts, (int, float)) or ts <= 0:
        return "未知时间"
    return datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d %H:%M")


def fmt_duration(seconds: Any) -> str:
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return "未知时长"
    if total <= 0:
        return "未知时长"
    return f"{total // 3600}h{total % 3600 // 60:02d}m"


def now_iso() -> str:
    return datetime.now(CST).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- 配置


def load_ups_from_conf(path: Path) -> list[dict[str, Any]]:
    """从 conf.py 读取 up_list（与钉钉推送 push_dingding_sign_by_up 共用同一份）。

    conf.py 只是纯数据赋值，直接按路径 exec 即可，不需要它成为包。
    字段统一规整成字符串：conf.py 里 mid / series_id 写 int 还是 str 都能用，
    否则 state 的 key 会一会儿 ``525121722:2825125`` 一会儿 ``525121722.0:...``，
    同一个 UP 被当成两个桶，去重就失效了。
    """
    if not path.is_file():
        raise FileNotFoundError(f"找不到 {path}")
    spec = importlib.util.spec_from_file_location("b2t_monitor_conf", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"无法加载 {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    items = getattr(module, "up_list", None)
    if not isinstance(items, list):
        raise ValueError(f"{path} 里没有 up_list（需要数组）")

    ups: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("mid") or "").strip()
        series_id = str(item.get("series_id") or "").strip()
        if not mid or not series_id:
            continue
        up = dict(item)
        up["mid"] = mid
        up["series_id"] = series_id
        up["current_mid"] = str(item.get("current_mid") or "").strip() or mid
        # 缺 upName 时用 conf.py 的 name，再缺就用 mid 兜底，保证日志和 payload 里都有名字
        up["upName"] = str(item.get("upName") or item.get("name") or mid).strip() or mid
        up["keys"] = [str(k) for k in (item.get("keys") or [])]
        ups.append(up)
    return ups


def load_base_url(path: Path) -> str:
    """从 config.json 读 insight.bili_video_base_url（只读这一项，UP 列表不在这里）。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("config.json 顶层不是对象")

    insight = raw.get("insight")
    insight = insight if isinstance(insight, dict) else {}

    base = str(
        insight.get("bili_video_base_url") or raw.get("bili_video_base_url") or ""
    ).strip()
    if not base:
        base = DEFAULT_BASE_URL
    if not base.endswith("/"):
        base += "/"
    return base


def cookie_header(text: str) -> str:
    """把 Netscape 格式或浏览器原始串统一成 Cookie 请求头的值。"""
    pairs: list[str] = []
    raw_lines: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) == 7:  # Netscape 格式
            pairs.append(f"{fields[5]}={fields[6]}")
        else:
            raw_lines.append(line)
    if pairs:
        return "; ".join(pairs)

    raw = " ".join(raw_lines).strip()
    if raw[:7].lower() == "cookie:":
        raw = raw[7:].strip()
    return raw


def load_cookie(config_dir: Path) -> str:
    """Cookie 优先级：环境变量 B2T_COOKIE > cookies.txt > cookies.runtime.txt。"""
    env = os.getenv("B2T_COOKIE", "").strip()
    if env:
        return cookie_header(env)

    for name in ("cookies.txt", "cookies.runtime.txt"):
        path = config_dir / name
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        value = cookie_header(text)
        if value:
            return value
    return ""


def apply_cookie(cookie: str) -> None:
    """把 cookie 写进 headers_bili，后续所有 B 站请求都带上它。

    cookie 为空时删掉这个键，避免发出空的 `Cookie:` 头（B 站会当成异常请求）。
    """
    if cookie:
        headers_bili["Cookie"] = cookie
    else:
        headers_bili.pop("Cookie", None)


def mask_cookie(cookie: str) -> str:
    """日志里只显示字段名和数量，绝不打印值。"""
    names = [p.split("=", 1)[0].strip() for p in cookie.split(";") if "=" in p]
    return f"{len(names)} 个字段（{'/'.join(names[:4])}{'…' if len(names) > 4 else ''}）"


# --------------------------------------------------------------------------- 网络


def build_opener(proxy: str) -> urllib.request.OpenerDirector:
    """默认直连（绕开系统代理），需要时才走 B2T_PROXY。"""
    if proxy:
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    else:
        handler = urllib.request.ProxyHandler({})
    return urllib.request.build_opener(handler)


def check_server(server: str, opener: urllib.request.OpenerDirector, timeout: float) -> str | None:
    """探活；返回 None 表示连不上。"""
    url = server.rstrip("/") + "/health"
    try:
        with opener.open(url, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")[:200]
    except Exception:  # noqa: BLE001 - 探活失败就是失败，不需要细分
        return None


def fetch_archives(
    up: dict[str, Any],
    *,
    page_size: int,
    opener: urllib.request.OpenerDirector,
    cookie: str,
    log: Log,
    retries: int = 3,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """拉一个合集的最新视频列表。"""
    params = {
        "mid": up["mid"],
        "current_mid": up.get("current_mid") or up["mid"],
        "series_id": up["series_id"],
        "only_normal": "true",
        "sort": "desc",
        "ps": str(page_size),
        "pn": "1",
        "web_location": "333.1387",
    }
    url = f"{BILI_API}/x/series/archives?{urllib.parse.urlencode(params)}"
    # 以 headers_bili 为基准（含 Cookie / UA / sec-* 一整套），只覆盖随 UP 变化的 Referer
    headers = dict(headers_bili)
    headers["Referer"] = (
        f"https://space.bilibili.com/{up['mid']}/channel/collectiondetail?sid={up['series_id']}"
    )
    if cookie:
        headers["Cookie"] = cookie
    else:
        headers.pop("Cookie", None)

    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            request = urllib.request.Request(url, headers=headers)
            with opener.open(request, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            if payload.get("code") != 0:
                raise RuntimeError(
                    f"接口返回 code={payload.get('code')} message={payload.get('message')}"
                )
            data = payload.get("data") or {}
            return list(data.get("archives") or [])
        except Exception as exc:  # noqa: BLE001 - 网络抖动、风控都归到这里重试
            last_exc = exc
            if attempt < retries:
                wait = 2**attempt
                log(
                    f"拉取「{up.get('upName') or up['mid']}」失败（第 {attempt} 次）：{exc}，{wait}s 后重试",
                    "WARN",
                )
                time.sleep(wait)
    raise RuntimeError(str(last_exc))


def submit_task(
    payload: dict[str, Any],
    *,
    server: str,
    opener: urllib.request.OpenerDirector,
    timeout: float,
) -> dict[str, Any]:
    """提交一个转写任务，返回服务端响应。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        server.rstrip("/") + "/api/tasks/transcribe",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with opener.open(request, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"HTTP {exc.code}：{detail}") from exc


# --------------------------------------------------------------------------- 状态


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": STATE_VERSION, "ups": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": STATE_VERSION, "ups": {}}
    if not isinstance(data, dict):
        return {"version": STATE_VERSION, "ups": {}}
    data.setdefault("version", STATE_VERSION)
    data.setdefault("ups", {})
    return data


def save_state(path: Path, state: dict[str, Any]) -> None:
    """原子写，避免断电写坏。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def acquire_lock(path: Path) -> Any:
    """单实例锁：返回句柄表示拿到；False 表示已被占用；None 表示平台不支持。"""
    try:
        import fcntl
    except ImportError:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "w", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


# --------------------------------------------------------------------------- 增量判定


def collect_newer(ordered_desc: list[dict[str, Any]], last_bvid: str) -> list[dict[str, Any]]:
    """找出比 last_bvid 更新的条目，按时间从旧到新返回。

    正常情况下 last_bvid 在列表里，取它前面（更新）的所有条目，
    这样两次轮询之间连发多条也不会漏。
    如果它已经不在前 N 条（停机太久被挤出），只取最新一条，
    避免把整页都当成新增一次性灌进去。
    """
    for index, item in enumerate(ordered_desc):
        if str(item.get("bvid") or "") == last_bvid:
            return list(reversed(ordered_desc[:index]))
    return ordered_desc[:1]


def filter_candidates(
    candidates: list[dict[str, Any]],
    *,
    seen: set[str],
    failed: dict[str, int],
    max_duration: int,
    max_age_hours: float,
    log: Log,
    name: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """按「时长 + 时效」过滤，返回 (待提交, 跳过原因列表)。"""
    now = time.time()
    accepted: list[dict[str, Any]] = []
    skipped: list[str] = []

    for item in candidates:
        bvid = str(item.get("bvid") or "")
        if not bvid or bvid in seen:
            continue
        if failed.get(bvid, 0) >= MAX_FAILED:
            continue

        duration = int(item.get("duration") or 0)
        pubdate = int(item.get("pubdate") or 0)

        if max_duration > 0 and duration >= max_duration:
            skipped.append(f"{bvid} 时长 {fmt_duration(duration)} ≥ 上限 {fmt_duration(max_duration)}")
            continue
        if max_age_hours > 0 and pubdate > 0:
            age_hours = (now - pubdate) / 3600
            if age_hours >= max_age_hours:
                skipped.append(f"{bvid} 发布距今 {age_hours:.1f}h ≥ 上限 {max_age_hours:g}h")
                continue

        accepted.append(item)

    if skipped:
        for text in skipped:
            log(f"「{name}」不符合条件，跳过：{text}", "WARN")
    return accepted, skipped


# --------------------------------------------------------------------------- 主流程


def process_up(
    up: dict[str, Any],
    *,
    args: argparse.Namespace,
    base_url: str,
    state: dict[str, Any],
    state_path: Path,
    opener: urllib.request.OpenerDirector,
    cookie: str,
    log: Log,
) -> int:
    """处理一个 UP，返回本轮提交成功的条数。"""
    name = up.get("upName") or str(up.get("mid"))
    key = f"{up['mid']}:{up['series_id']}"
    bucket = state["ups"].setdefault(key, {})

    last_bvid = str(bucket.get("last_bvid") or "")
    seen: dict[str, None] = {b: None for b in (bucket.get("seen") or [])}
    failed: dict[str, int] = {str(k): int(v) for k, v in (bucket.get("failed") or {}).items()}

    archives = fetch_archives(
        up, page_size=args.page_size, opener=opener, cookie=cookie, log=log, timeout=args.timeout
    )
    if not archives:
        log(f"「{name}」返回空列表，跳过", "WARN")
        return 0

    ordered_desc = sorted(archives, key=lambda a: a.get("pubdate") or 0, reverse=True)
    latest = ordered_desc[0]
    latest_bvid = str(latest.get("bvid") or "")

    # ---------- 首次监控：只记基线 ----------
    if not last_bvid:
        if args.backfill <= 0:
            seen[latest_bvid] = None
            bucket.update(
                {
                    "last_bvid": latest_bvid,
                    "last_pubdate": latest.get("pubdate"),
                    "seen": list(seen)[-SEEN_KEEP:],
                    "failed": failed,
                    "last_check": now_iso(),
                }
            )
            log(
                f"「{name}」首次监控：基线设为 {latest_bvid}"
                f"（{fmt_ts(latest.get('pubdate'))} {latest.get('title', '')[:24]}），本轮不提交。"
                f"后续只看这条之后的新视频"
            )
            if not args.dry_run:
                save_state(state_path, state)
            return 0

        candidates = list(reversed(ordered_desc[: args.backfill]))
        log(f"「{name}」首次监控：按 --backfill {args.backfill} 检查最近 {len(candidates)} 条")
    else:
        candidates = collect_newer(ordered_desc, last_bvid)
        if not candidates:
            log(f"「{name}」无新增（最新 {latest_bvid}，未变）")
            bucket["last_check"] = now_iso()
            if not args.dry_run:
                save_state(state_path, state)
            return 0
        log(f"「{name}」发现 {len(candidates)} 条新增（上次 {last_bvid} → 最新 {latest_bvid}）")

    # ---------- 时长 + 时效过滤 ----------
    pending, skipped = filter_candidates(
        candidates,
        seen=set(seen),
        failed=failed,
        max_duration=args.max_duration,
        max_age_hours=args.max_age_hours,
        log=log,
        name=name,
    )
    # 被跳过的只记日志、不写进 seen：否则以后想改参数补跑也补不回来了
    # （具体原因已在 filter_candidates 里逐条打印）

    if len(pending) > args.max_per_round:
        log(
            f"「{name}」本轮待提交 {len(pending)} 条，只处理最早的 {args.max_per_round} 条，其余下轮继续",
            "WARN",
        )
        pending = pending[: args.max_per_round]

    # ---------- 提交 ----------
    submitted = 0
    retry_later = False
    for item in pending:
        bvid = str(item.get("bvid") or "")
        title = str(item.get("title") or "")
        payload: dict[str, Any] = {
            "link": base_url + bvid,
            "title": title,
            "upName": name,
            "mid": str(up["mid"]),
            "bvid": bvid,
        }
        if cookie:
            payload["biliCookie"] = cookie

        tag = f"{bvid}  {fmt_ts(item.get('pubdate'))}  时长 {fmt_duration(item.get('duration'))}"

        if args.dry_run:
            log(f"[dry-run] 将提交 {tag}  {title[:36]}")
            submitted += 1
            continue

        try:
            result = submit_task(payload, server=args.server, opener=opener, timeout=args.timeout)
            task_id = (result or {}).get("task_id")
            log(f"已提交 {tag}  {title[:36]}  -> task_id={task_id}")
            seen[bvid] = None
            failed.pop(bvid, None)
            submitted += 1
        except Exception as exc:  # noqa: BLE001 - 单条失败不影响其它
            count = failed.get(bvid, 0) + 1
            failed[bvid] = count
            if count >= MAX_FAILED:
                seen[bvid] = None
                failed.pop(bvid, None)
                log(f"提交失败 {bvid}（第 {count} 次，已达上限，不再重试）：{exc}", "ERROR")
            else:
                retry_later = True
                log(f"提交失败 {bvid}（第 {count} 次，下轮重试）：{exc}", "ERROR")
        time.sleep(max(0.0, args.submit_delay))

    # ---------- 推进基线 ----------
    # 只有「本轮该做的都做完了」才把 last_bvid 推到最新，
    # 否则下轮还能重新收集到这些条目（已成功的靠 seen 挡掉，不会重复提交）。
    # dry-run 不模拟推进，避免误导。
    if not args.dry_run:
        remaining = len(pending) - sum(1 for p in pending if str(p.get("bvid")) in seen)
        if retry_later or remaining > 0:
            log(f"「{name}」仍有待处理条目，基线暂不推进（保持 {last_bvid or '空'}）", "WARN")
        else:
            bucket["last_bvid"] = latest_bvid
            bucket["last_pubdate"] = latest.get("pubdate")
            bucket["last_check"] = now_iso()
            if submitted:
                bucket["last_submit_at"] = now_iso()
                bucket["total_submitted"] = int(bucket.get("total_submitted") or 0) + submitted

    bucket["seen"] = list(seen)[-SEEN_KEEP:]
    bucket["failed"] = failed
    if not args.dry_run:
        save_state(state_path, state)
    return submitted


def run_round(
    *,
    args: argparse.Namespace,
    ups: list[dict[str, Any]],
    base_url: str,
    state: dict[str, Any],
    state_path: Path,
    opener: urllib.request.OpenerDirector,
    cookie: str,
    log: Log,
) -> int:
    total = 0
    for up in ups:
        try:
            total += process_up(
                up,
                args=args,
                base_url=base_url,
                state=state,
                state_path=state_path,
                opener=opener,
                cookie=cookie,
                log=log,
            )
        except Exception as exc:  # noqa: BLE001 - 一个 UP 挂了不影响别的
            log(f"处理「{up.get('upName') or up['mid']}」出错：{exc}", "ERROR")
    return total


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    # UP 列表在 conf.py 里；B2T_CONF_DIR 可把整个 .b2t 换到挂载目录
    conf_dir = os.getenv("B2T_CONF_DIR", "").strip()
    default_conf = Path(conf_dir).expanduser() / "conf.py" if conf_dir else RUNTIME / "conf.py"
    parser = argparse.ArgumentParser(
        description="轮询 B 站 UP 合集，发现符合条件的新视频后提交给 bili-live-ai-summary 转写服务",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--config", default=str(RUNTIME / "config.json"), help="配置文件路径（只取 bili_video_base_url）")
    parser.add_argument(
        "--conf",
        default=str(default_conf),
        help="UP 列表所在文件（up_list），默认 .b2t/conf.py，可用 B2T_CONF_DIR 指定目录",
    )
    parser.add_argument(
        "--state",
        default=os.getenv("B2T_MONITOR_STATE", "").strip() or str(RUNTIME / "monitor_state.json"),
        help="去重状态文件（也可用 B2T_MONITOR_STATE 指定，容器重建时指向挂载目录）",
    )
    parser.add_argument(
        "--server", default=os.getenv("B2T_SERVER", DEFAULT_SERVER), help="转写服务地址"
    )
    parser.add_argument("--once", action="store_true", help="只跑一轮就退出（适合 cron）")
    parser.add_argument("--init", action="store_true", help="初始化基线，本轮绝不提交")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="常驻模式轮询间隔（秒）")
    parser.add_argument("--page-size", type=int, default=30, help="每次拉取的视频条数")
    parser.add_argument("--backfill", type=int, default=0, help="首次监控时额外检查最近 N 条")
    parser.add_argument("--max-duration", type=int, default=DEFAULT_MAX_DURATION, help="时长上限（秒），0 表示不限")
    parser.add_argument(
        "--max-age-hours", type=float, default=DEFAULT_MAX_AGE_HOURS,
        help="发布时间距今上限（小时），0 表示不限",
    )
    parser.add_argument("--max-per-round", type=int, default=5, help="每个 UP 每轮最多提交几条")
    parser.add_argument("--submit-delay", type=float, default=3.0, help="两次提交之间的间隔（秒）")
    parser.add_argument("--timeout", type=float, default=20.0, help="单次请求超时（秒）")
    parser.add_argument("--proxy", default=os.getenv("B2T_PROXY", ""), help="HTTP 代理；留空则直连")
    parser.add_argument("--dry-run", action="store_true", help="只打印会提交什么，不改状态")
    parser.add_argument(
        "--log-file",
        default=os.getenv("B2T_MONITOR_LOG", "").strip() or str(RUNTIME / "monitor.log"),
        help="日志文件；默认 .b2t/monitor.log，也可用 B2T_MONITOR_LOG 指定",
    )
    parser.add_argument("--no-log-file", action="store_true", help="只输出到控制台，不写日志文件")
    parser.add_argument(
        "--log-max-bytes", type=int, default=5 * 1024 * 1024, help="日志超过这个大小轮转为 .1"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.init:
        args.once = True
        args.backfill = 0

    log_path = None if args.no_log_file else Path(args.log_file)

    log = Log(log_path, args.log_max_bytes)
    if log_path is not None and not args.once:
        log(f"日志文件：{log_path.resolve()}（超过 {args.log_max_bytes // 1024 // 1024}MB 轮转）")
    config_path = Path(args.config)
    if not config_path.exists():
        # 兼容几种跑法：从别的工作目录调用、或配置临时放在仓库根
        for alt in (Path.cwd() / ".b2t" / "config.json", ROOT / "config.json"):
            if alt.exists():
                config_path = alt
                break
    if not config_path.exists():
        log(f"配置文件不存在：{args.config}", "ERROR")
        return 2

    try:
        base_url = load_base_url(config_path)
    except (OSError, ValueError) as exc:
        log(f"读取 {config_path} 失败：{exc}", "ERROR")
        return 2

    conf_path = Path(args.conf)
    if not conf_path.exists():
        # 兼容：conf.py 与 config.json 同目录时优先用它
        alt = config_path.parent / "conf.py"
        if alt.exists():
            conf_path = alt
    try:
        ups = load_ups_from_conf(conf_path)
    except (OSError, ValueError) as exc:
        log(f"读取 UP 列表失败：{exc}", "ERROR")
        log(
            "UP 列表在 conf.py 的 up_list 里（与钉钉推送共用），config.json 不再维护 monitor_ups",
            "ERROR",
        )
        return 2

    if not ups:
        log(
            f"{conf_path} 的 up_list 里没有可用条目（每项需要 mid 和 series_id）",
            "ERROR",
        )
        return 2

    # 把实际读到的配置打出来，避免「以为没读配置」的困惑
    log(f"配置文件：{config_path.resolve()}（链接前缀）")
    log(f"UP 配置：{conf_path.resolve()}（up_list，共 {len(ups)} 项）")
    log(f"链接前缀：{base_url}")
    for up in ups:
        keys = ",".join(up["keys"]) or "（未配 keys，不会推钉钉）"
        log(
            f"  监控「{up['upName']}」mid={up['mid']} series_id={up['series_id']}"
            f" current_mid={up.get('current_mid') or up['mid']} 钉钉={keys}"
        )

    config_dir = config_path.parent
    state_path = Path(args.state)
    log(f"状态文件：{state_path.resolve()}")
    lock = acquire_lock(config_dir / "monitor.lock")
    if lock is False:
        log("已有一个 monitor 进程在跑，本轮退出（避免重复提交）", "ERROR")
        return 1

    opener = build_opener(args.proxy)
    cookie = load_cookie(config_dir)
    apply_cookie(cookie)
    log(
        f"启动：{len(ups)} 个 UP，服务 {args.server}，间隔 {args.interval}s，"
        f"时长上限 {fmt_duration(args.max_duration)}，时效上限 {args.max_age_hours:g}h，"
        f"Cookie {'已加载 ' + mask_cookie(cookie) if cookie else '未提供（匿名访问）'}"
    )

    health = check_server(args.server, opener, min(args.timeout, 5.0))
    if health is None:
        log(f"转写服务连不上：{args.server}/health（先确认端口映射和服务状态）", "ERROR")
        if args.once and not args.dry_run:
            return 2
        log("继续执行，等服务起来后再提交", "WARN")

    stop = False

    def _handle(signum: int, _frame: Any) -> None:
        nonlocal stop
        log(f"收到信号 {signum}，本轮结束后退出")
        stop = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle)
        except (OSError, ValueError):
            pass

    state = load_state(state_path)
    try:
        while True:
            started = time.time()
            # 每轮重新读一次：cookies.txt 可能被替换，cookies.runtime.txt 也可能刚刷新
            fresh = load_cookie(config_dir)
            if fresh != cookie:
                cookie = fresh
                apply_cookie(cookie)
                log(f"Cookie 已更新：{mask_cookie(cookie) if cookie else '无（匿名访问）'}")
            submitted = run_round(
                args=args,
                ups=ups,
                base_url=base_url,
                state=state,
                state_path=state_path,
                opener=opener,
                cookie=cookie,
                log=log,
            )
            log(f"本轮结束：提交 {submitted} 条，耗时 {time.time() - started:.1f}s")
            if args.once or stop:
                break
            deadline = started + args.interval
            while not stop and time.time() < deadline:
                time.sleep(min(5.0, deadline - time.time()))
    finally:
        log.close()
        if lock is not None and lock is not False:
            try:
                lock.close()
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
