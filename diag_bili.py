#!/usr/bin/env python
"""B 站 412 现场诊断（纯标准库，可直接在服务器/容器里跑）。

    python diag_bili.py                          # 直连诊断
    B2T_COOKIE="SESSDATA=xxx; ..." python diag_bili.py
    B2T_PROXY=http://ip:port python diag_bili.py

设计目的：把「412 到底是缺 buvid3 指纹 / 缺浏览器头 / IP 被风控 / 代理变量捣乱」
一次性区分开。核心是第 5 节的页面矩阵：同一台机器、同一个 IP，只改请求特征，
看哪一组能让视频页从 412 变 200，那组就是答案。

脚本只读不写，不改任何配置。
退出码：0 = 有可用方案；1 = 被拦且暂无解；2 = 网络层不通。
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request

BV = os.getenv("B2T_DIAG_BV", "BV1QQ4y1X7Ao")
UA = os.getenv("B2T_USER_AGENT") or (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)

# A 组：当前下载器实际发送的头部（UA + Referer + Accept-Language）
BASE_HEADERS = {
    "User-Agent": UA,
    "Referer": "https://www.bilibili.com/",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# C 组：真浏览器导航页面时会带的完整头部（Sec-Fetch / sec-ch-ua / Accept html）
FULL_HEADERS = {
    **BASE_HEADERS,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Encoding": "identity",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="130", "Google Chrome";v="130", "Not?A_Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

TIMEOUT = 15.0

PAGE_URL = f"https://www.bilibili.com/video/{BV}"
API_URL = f"https://api.bilibili.com/x/web-interface/view?bvid={BV}"
SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"
ZONE_URL = "https://api.bilibili.com/x/web-interface/zone"


def _opener(proxy: str | None = None) -> urllib.request.OpenerDirector:
    """proxy=None 用环境变量里的代理；proxy='' 明令直连；否则用指定代理。"""
    if proxy is None:
        return urllib.request.build_opener()
    if proxy == "":
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    return urllib.request.build_opener(handler)


def _fetch(url: str, *, proxy: str | None = None, headers: dict | None = None) -> dict:
    """发一个 GET，返回 {status, body, error, elapsed_ms}。"""
    started = time.monotonic()
    req = urllib.request.Request(url, headers=headers if headers is not None else BASE_HEADERS)
    try:
        with _opener(proxy).open(req, timeout=TIMEOUT) as resp:
            return {
                "status": resp.status,
                "body": resp.read(8192).decode("utf-8", "replace"),
                "error": "",
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
    except urllib.error.HTTPError as exc:
        # 412 也算「有响应」，绝不能和网络不通混在一起
        try:
            body = exc.read(2048).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 读错误体失败不影响结论
            body = ""
        return {
            "status": exc.code,
            "body": body,
            "error": f"HTTP {exc.code} {exc.reason}",
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - URLError/超时/TLS 都归到网络层
        return {
            "status": 0,
            "body": "",
            "error": f"{type(exc).__name__}: {exc}",
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }


def _json_code(body: str) -> int | None:
    try:
        return int(json.loads(body).get("code"))
    except (ValueError, TypeError, AttributeError):
        return None


def _line(label: str, result: dict) -> None:
    if result["status"] == 0:
        print(f"  {label:<26} 失败  {result['error']}")
        return
    code = _json_code(result["body"])
    extra = f" code={code}" if code is not None else ""
    print(f"  {label:<26} HTTP {result['status']}{extra}  {result['elapsed_ms']}ms")


def _section(title: str) -> None:
    print(f"\n== {title} ==")


def _cookie_header(fingerprint: dict[str, str]) -> str:
    pairs = []
    if fingerprint.get("b_3"):
        pairs.append(f"buvid3={fingerprint['b_3']}")
    if fingerprint.get("b_4"):
        pairs.append(f"buvid4={fingerprint['b_4']}")
    return "; ".join(pairs)


def _write_cookie_file(raw: str, path: str) -> str | None:
    """把 'SESSDATA=x; bili_jct=y' 之类的串写成 Netscape cookie 文件。"""
    pairs = []
    for chunk in raw.replace("\n", ";").split(";"):
        name, sep, value = chunk.strip().partition("=")
        if sep and name.strip() and value.strip():
            pairs.append((name.strip(), value.strip()))
    if not pairs:
        return None
    lines = ["# Netscape HTTP Cookie File", "# diag 生成"]
    lines += ["\t".join([".bilibili.com", "TRUE", "/", "FALSE", "0", n, v]) for n, v in pairs]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return path


def _probe_ytdlp(workspace: str) -> None:
    """用真实提取器逐个配置试，看哪一组能让 yt-dlp 过关（结论直接可落地）。"""
    _section("6. yt-dlp 实测矩阵（download=False）")
    try:
        from yt_dlp import YoutubeDL
    except ImportError:
        print("  未安装 yt-dlp（容器外可能没装），跳过")
        return

    cookie_file = os.path.join(workspace, "cookies.anon.txt")
    has_fp = os.path.exists(cookie_file)
    print(f"  指纹文件：{cookie_file} -> {'存在' if has_fp else '不存在'}")
    login = os.getenv("B2T_COOKIE", "").strip()
    proxy = os.getenv("B2T_PROXY", "").strip()

    login_file = ""
    if login:
        login_file = _write_cookie_file(login, os.path.join(workspace, "cookies.diag.txt")) or ""

    cases: list[tuple[str, dict]] = []
    base = {"quiet": True, "no_warnings": True, "noplaylist": True}

    opts = {**base, "http_headers": BASE_HEADERS}
    if has_fp:
        opts["cookiefile"] = cookie_file
    cases.append(("① 当前下载器配置（UA/Referer + 指纹）", opts))

    opts = {**base, "http_headers": FULL_HEADERS}
    if has_fp:
        opts["cookiefile"] = cookie_file
    cases.append(("② 完整浏览器头 + 指纹", opts))

    if login_file:
        cases.append(("③ 完整浏览器头 + 登录 Cookie", {**base, "http_headers": FULL_HEADERS, "cookiefile": login_file}))
    if proxy:
        opts = {**base, "http_headers": BASE_HEADERS, "proxy": proxy}
        if has_fp:
            opts["cookiefile"] = cookie_file
        cases.append((f"④ 走代理 {proxy}", opts))

    winner = ""
    for label, case_opts in cases:
        try:
            with YoutubeDL(case_opts) as ydl:
                info = ydl.extract_info(PAGE_URL, download=False)
            print(f"  ✅ {label}：{info.get('title')}")
            winner = winner or label
        except Exception as exc:  # noqa: BLE001 - 失败信息就是要看的结果
            print(f"  ❌ {label}：{str(exc).splitlines()[0][:120]}")

    if winner:
        print(f"  可用配置：{winner}（把该配置固化进下载器即可）")
    else:
        print("  全部失败 → 该 IP 在页面层被拦，只能换出口或换登录 Cookie。")



def main() -> int:
    print(f"目标视频：{BV}")
    print(f"UA：{UA}")

    # 1) 代理环境变量：容器里最容易忽略，yt-dlp / urllib 都会读
    _section("1. 代理环境变量")
    proxy_env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy", "b2t_proxy"}
    }
    print(f"  {proxy_env if proxy_env else '无（直连）'}")

    # 2) DNS
    _section("2. DNS 解析")
    for host in ("www.bilibili.com", "api.bilibili.com"):
        try:
            addrs = sorted({item[4][0] for item in socket.getaddrinfo(host, 443)})
            print(f"  {host:<18} {', '.join(addrs[:6])}{' ...' if len(addrs) > 6 else ''}")
        except OSError as exc:
            print(f"  {host:<18} 解析失败 {exc}")

    # 3) TLS：颁发者异常说明链路被中间人代理劫持
    _section("3. TLS 证书")
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection(("api.bilibili.com", 443), timeout=TIMEOUT) as sock:
            with ctx.wrap_socket(sock, server_hostname="api.bilibili.com") as tls:
                cert = tls.getpeercert()
        issuer = dict(x[0] for x in cert.get("issuer", ()))
        print(f"  颁发者：{issuer.get('organizationName', '未知')} / {issuer.get('commonName', '')}")
        print(f"  有效期至：{cert.get('notAfter', '')}")
    except Exception as exc:  # noqa: BLE001 - 只做提示
        print(f"  握手失败：{type(exc).__name__}: {exc}")

    # 4) 出口 IP：B 站自己看到的地区，比第三方查询更权威
    _section("4. 出口 IP（B 站视角）")
    zone = _fetch(ZONE_URL, proxy="")
    egress: dict = {}
    try:
        egress = json.loads(zone["body"])["data"]
    except (ValueError, KeyError, TypeError):
        pass
    if egress:
        print(
            f"  {egress.get('addr', '')}  "
            f"{egress.get('country', '')}{egress.get('province', '')}{egress.get('city', '')}"
            f"  运营商={egress.get('isp', '')}"
        )
    else:
        print(f"  查询失败：{zone['error'] or zone['body'][:80]}")

    # 5) 核心：接口 + 页面矩阵
    _section("5. 探测矩阵（全部直连，绕过环境代理）")
    spi = _fetch(SPI_URL, proxy="")
    fingerprint: dict[str, str] = {}
    try:
        fingerprint = json.loads(spi["body"])["data"]
    except (ValueError, KeyError, TypeError):
        pass
    buvid = _cookie_header(fingerprint)

    print("  -- 接口（api.bilibili.com）--")
    api = _fetch(API_URL, proxy="")
    api_buvid = _fetch(API_URL, proxy="", headers={**BASE_HEADERS, "Cookie": buvid}) if buvid else {}
    _line("view（裸请求）", api)
    if api_buvid:
        _line("view + buvid3/4", api_buvid)

    print("  -- 视频页面（www.bilibili.com，yt-dlp 就卡在这一步）--")
    page_a = _fetch(PAGE_URL, proxy="", headers=BASE_HEADERS)
    _line("A 仅 UA/Referer", page_a)
    page_b = _fetch(PAGE_URL, proxy="", headers={**BASE_HEADERS, "Cookie": buvid}) if buvid else {}
    if page_b:
        _line("B + buvid3/4", page_b)
    page_c = _fetch(PAGE_URL, proxy="", headers={**FULL_HEADERS, "Cookie": buvid}) if buvid else {}
    if page_c:
        _line("C + 完整浏览器头", page_c)
    page_c2 = _fetch(PAGE_URL, proxy="", headers=FULL_HEADERS)
    _line("C' 仅完整浏览器头（无 cookie）", page_c2)

    login_cookie = os.getenv("B2T_COOKIE", "").strip()
    api_login = page_login = {}
    if login_cookie:
        print("  -- 登录 Cookie 对照 --")
        api_login = _fetch(API_URL, proxy="", headers={**BASE_HEADERS, "Cookie": login_cookie})
        page_login = _fetch(PAGE_URL, proxy="", headers={**FULL_HEADERS, "Cookie": login_cookie})
        _line("view + 登录 Cookie", api_login)
        _line("页面 + 登录 Cookie", page_login)

    # 6) yt-dlp 实测 + 7) 代理对照
    _probe_ytdlp(os.getenv("B2T_WORKSPACE", ".b2t"))

    proxy = os.getenv("B2T_PROXY", "").strip()
    api_proxy = {}
    if proxy:
        _section(f"7. 走代理 {proxy}")
        api_proxy = _fetch(API_URL, proxy=proxy)
        _line("view 经代理", api_proxy)

    # 8) 结论：按“页面能否 200”下判断，因为 yt-dlp 第一步就是拉页面
    _section("结论")
    if page_a["status"] == 0:
        print("  网络层不通：先查防火墙 / DNS / 代理，服务器根本发不出请求。")
        return 2

    if page_a["status"] == 200:
        print("  直连正常（A 组就 200），问题在下载器运行环境，检查容器内代理变量与 cookiefile。")
        return 0

    # 页面被拦，逐级找是哪一组解除的
    for label, result in (
        ("B（+buvid3/4）", page_b),
        ("C（完整浏览器头 + buvid3/4）", page_c),
        ("C'（仅完整浏览器头）", page_c2),
        ("登录 Cookie", page_login),
    ):
        if result and result["status"] == 200:
            print(f"  页面在 {label} 下恢复 200 → 这就是缺失的那一环。")
            if label.startswith("B"):
                print("  说明只要 buvid3/4；若下载器已自动补指纹仍失败，检查它是否真的落盘生效。")
            else:
                print("  说明 B 站页面 WAF 还校验浏览器指纹头，直接把对应头部加进下载器即可。")
            return 0

    if api_proxy and api_proxy["status"] == 200:
        print("  页面全程 412，但代理出口的接口 200 → 直接配 B2T_PROXY=http://ip:port。")
        return 0

    country = str(egress.get("country") or "")
    print("  页面对所有请求特征都返回 412 → 这个 IP 在页面层被墙，与头部无关。")
    if country and country != "中国":
        print(f"  佐证：B 站看到你的出口在 {country}。")
    print("  两条路：① 加登录 Cookie（SESSDATA 那串）再跑一次；")
    print("          ② B2T_PROXY 换到家宽/移动网络出口。仅靠改代码解决不了。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
