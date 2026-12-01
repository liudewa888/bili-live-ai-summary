from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from b2t.config import Settings
from b2t.downloaders.base import Downloader
from b2t.models import DownloadResult, SourceRef

log = logging.getLogger(__name__)

# B 站会校验 UA / Referer，机房 IP 上缺失这两项极易触发 412 风控。
# 可用 B2T_USER_AGENT 覆盖（UA 过期或被针对时换一个）。
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)

# 匿名指纹：B 站网页首次访问时会自动下发 buvid3/buvid4，之后请求都带着它。
# 缺这个的裸请求在机房 IP 上几乎必 412，而 /x/frontend/finger/spi 本身不拦。
FINGERPRINT_URL = "https://api.bilibili.com/x/frontend/finger/spi"
ANON_COOKIE_FILE_NAME = "cookies.anon.txt"
ANON_COOKIE_TTL = 7 * 24 * 3600  # buvid3 变化不频繁，缓存 7 天足够


def _http_headers() -> dict[str, str]:
    """下载/取信息时统一携带的请求头，模拟正常浏览器访问。"""
    ua = os.getenv("B2T_USER_AGENT", "").strip() or DEFAULT_USER_AGENT
    return {
        "User-Agent": ua,
        "Referer": "https://www.bilibili.com/",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }


def _proxy_option() -> str | None:
    """代理策略：显式 B2T_PROXY 优先；否则默认禁用系统代理（B2T_USE_PROXY=1 才放行）。

    返回 None 表示不设置该选项（交给 yt-dlp 自己读系统/环境代理），
    返回 "" 表示明确禁用代理。B 站 CDN 常封代理出口，默认直连反而更稳；
    但机房 IP 被 412 时，指定一个干净的代理往往是唯一解。
    """
    explicit = os.getenv("B2T_PROXY", "").strip()
    if explicit:
        return explicit
    use_proxy = os.getenv("B2T_USE_PROXY", "").strip().lower() in {"1", "true", "yes", "on"}
    return None if use_proxy else ""


def _opener() -> urllib.request.OpenerDirector:
    """按 _proxy_option 的语义构造 opener（None=跟随系统，''=直连，其余=指定代理）。"""
    proxy = _proxy_option()
    if proxy is None:
        return urllib.request.build_opener()
    if proxy == "":
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))


def _fetch_fingerprint(timeout: float = 10.0) -> dict[str, str]:
    """取匿名指纹（buvid3/buvid4）。失败返回空 dict，绝不阻断下载流程。"""
    request = urllib.request.Request(FINGERPRINT_URL, headers=_http_headers())
    try:
        with _opener().open(request, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log.debug("获取 B 站匿名指纹失败：%s", exc)
        return {}
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return {}
    return {key: str(value) for key, value in data.items() if value}


def ensure_anonymous_cookie(settings: Settings, *, force: bool = False) -> Path | None:
    """确保 workspace 下有一份带 buvid3 的匿名 cookie 文件，返回其路径。

    缓存命中直接复用，避免每次下载都多打一次网络请求；
    B2T_ANON_COOKIE=0 可关闭该行为（回到纯匿名裸请求）。
    """
    if os.getenv("B2T_ANON_COOKIE", "").strip().lower() in {"0", "false", "no", "off"}:
        return None

    path = settings.workspace_root / ANON_COOKIE_FILE_NAME
    if not force and path.exists() and (time.time() - path.stat().st_mtime) < ANON_COOKIE_TTL:
        return path

    fingerprint = _fetch_fingerprint()
    buvid3 = fingerprint.get("b_3", "")
    if not buvid3:
        # 拿不到就沿用旧文件（若有），没有就继续匿名下载
        return path if path.exists() else None

    rows = [(".bilibili.com", "TRUE", "/", "FALSE", "0", "buvid3", buvid3)]
    if fingerprint.get("b_4"):
        rows.append((".bilibili.com", "TRUE", "/", "FALSE", "0", "buvid4", fingerprint["b_4"]))
    rows.append((".bilibili.com", "TRUE", "/", "FALSE", "0", "b_nut", str(int(time.time()))))

    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Netscape HTTP Cookie File", "# 由 bili-live-ai-summary 自动获取的匿名指纹（buvid3）"]
    lines += ["\t".join(row) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)
    return path


class YtDlpDownloader(Downloader):
    name = "yt-dlp"

    def __init__(self, *, audio_only: bool = True) -> None:
        # 转写只需要音轨，默认只拉音频流，省带宽与磁盘
        self.audio_only = audio_only

    def download(
        self,
        source: SourceRef,
        settings: Settings,
        *,
        progress=None,
        cookie: str | None = None,
    ) -> DownloadResult:
        if source.kind != "bilibili":
            raise ValueError("yt-dlp downloader only supports bilibili sources")

        settings.ensure_directories()

        # 同一视频已下载过：直接复用本地文件，只补抓标题等元数据（不再拉媒体流）
        cached = _find_cached_download(source, settings.downloads_dir)
        if cached is not None:
            title, metadata = _fetch_info_light(
                source, settings=settings, cookie=_cookie_file_path(cookie, settings)
            )
            metadata["reused_download"] = True
            if progress is not None:
                progress.running("downloading", message="download_cached", stage_progress=1.0)
            return DownloadResult(
                source=source,
                video_path=cached,
                title=title,
                webpage_url=metadata.get("webpage_url") or source.url,
                metadata=metadata,
            )

        try:
            from yt_dlp import YoutubeDL
        except ImportError as exc:
            raise RuntimeError(
                "yt-dlp is not installed. Run `uv sync` to install the core dependencies."
            ) from exc

        # 判断「到底带没带 Cookie」要按实际生效的 cookie 文件算：
        # 请求级 biliCookie、B2T_COOKIE_FILE、workspace/cookies.txt 三选一都可能命中，
        # 只看请求参数会把「文件里有 Cookie」误报成「没带 Cookie」。
        effective_cookie = _cookie_file_path(cookie, settings)
        has_cookie = effective_cookie is not None and effective_cookie.exists()

        ydl_opts = self._build_ydl_opts(source, settings, cookie=cookie)

        # 没有登录 Cookie 时补一份匿名指纹：B 站机房 IP 上裸请求必 412，
        # 而网页首次访问本来就会自动拿到 buvid3，这里等价重现该行为。
        has_fingerprint = False
        if not has_cookie:
            anon_cookie = ensure_anonymous_cookie(settings)
            if anon_cookie is not None and anon_cookie.exists():
                ydl_opts["cookiefile"] = str(anon_cookie)
                has_fingerprint = True
        if progress is not None:
            def progress_hook(data: dict[str, Any]) -> None:
                status = data.get("status")
                if status == "downloading":
                    total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
                    downloaded = data.get("downloaded_bytes") or 0
                    stage_progress = (downloaded / total) if total else None
                    progress.running(
                        "downloading",
                        message="downloading",
                        stage_progress=stage_progress,
                        indeterminate=stage_progress is None,
                    )
                elif status == "finished":
                    progress.running("downloading", message="download_finished", stage_progress=1.0)
            ydl_opts["progress_hooks"] = [progress_hook]
            ydl_opts["noprogress"] = False

        with YoutubeDL(ydl_opts) as ydl:
            try:
                info = ydl.extract_info(
                    source.url or f"https://www.bilibili.com/video/{source.bv}", download=True
                )
            except Exception as exc:  # noqa: BLE001 - 包装成可读错误，附 Cookie 提示
                raise RuntimeError(
                    _download_error_message(
                        exc, has_cookie=has_cookie, has_fingerprint=has_fingerprint
                    )
                ) from exc
            if "entries" in info and info["entries"]:
                info = info["entries"][0]
            info = ydl.sanitize_info(info)

            video_path = self._resolve_video_path(ydl, info)
            if not video_path.exists():
                raise RuntimeError(f"yt-dlp reported success but no file was found at {video_path}")

        return DownloadResult(
            source=source,
            video_path=video_path,
            title=info.get("title"),
            webpage_url=info.get("webpage_url") or source.url,
            metadata={
                "title": info.get("title"),
                "uploader": info.get("uploader"),
                "duration": info.get("duration"),
                "id": info.get("id"),
                "webpage_url": info.get("webpage_url") or source.url,
                "audio_only": self.audio_only,
            },
        )

    def _build_ydl_opts(
        self, source: SourceRef, settings: Settings, *, cookie: str | None = None
    ) -> dict[str, Any]:
        ydl_opts: dict[str, Any] = {
            "noplaylist": True,
            "outtmpl": str(settings.downloads_dir / "%(id)s.%(ext)s"),
            "noprogress": True,
            "quiet": True,
            "no_warnings": True,
        }

        if self.audio_only:
            # 优先纯音频流；未登录 B 站只给混合流时回退到最小可用视频流
            ydl_opts["format"] = "bestaudio/best"
        else:
            ydl_opts["format"] = "bv*+ba/b"
            ydl_opts["merge_output_format"] = "mp4"

        # 模拟浏览器：B 站对缺少 UA / Referer 的请求直接返回 412
        ydl_opts["http_headers"] = _http_headers()

        # Cookie 优先级：请求级 biliCookie > B2T_COOKIE_FILE > workspace/cookies.txt
        cookie_path = _cookie_file_path(cookie, settings)
        if cookie_path is not None and cookie_path.exists():
            ydl_opts["cookiefile"] = str(cookie_path)

        # 代理策略见 _proxy_option：默认禁用以避开被封的代理出口
        proxy = _proxy_option()
        if proxy is not None:
            ydl_opts["proxy"] = proxy

        if source.page is not None:
            ydl_opts["playlist_items"] = str(source.page)
            ydl_opts["noplaylist"] = False
            ydl_opts["outtmpl"] = str(settings.downloads_dir / "%(id)s.%(playlist_index)02d.%(ext)s")
        return ydl_opts

    def _resolve_video_path(self, ydl: Any, info: dict[str, Any]) -> Path:
        requested_downloads = info.get("requested_downloads") or []
        for requested in requested_downloads:
            filepath = requested.get("filepath")
            if filepath:
                return Path(filepath)

        prepared = Path(ydl.prepare_filename(info))
        if prepared.exists():
            return prepared

        merged_mp4 = prepared.with_suffix(".mp4")
        if merged_mp4.exists():
            return merged_mp4

        return prepared


def _find_cached_download(source: SourceRef, downloads_dir: Path) -> Path | None:
    """按 BV 号查找已下载的本地文件（含分 P 命名变体），命中且非空即复用。"""
    if not source.bv:
        return None
    partial_suffixes = (".part", ".ytdl", ".temp", ".tmp", ".aria2")
    candidates: list[Path] = []
    for pattern in (f"{source.bv}.*", f"{source.bv}.*.*"):
        for path in downloads_dir.glob(pattern):
            if not path.is_file() or path.stat().st_size <= 0:
                continue
            if path.name.lower().endswith(partial_suffixes):
                continue  # 半成品下载文件不能当完整缓存
            candidates.append(path)
    if not candidates:
        return None
    # 多个候选时取最新的
    return max(candidates, key=lambda p: p.stat().st_mtime)


COOKIE_FILE_NAME = "cookies.runtime.txt"
COOKIE_DOMAIN = ".bilibili.com"


def _normalize_cookie(raw: str) -> list[tuple[str, str]]:
    """把 'SESSDATA=x; bili_jct=y' / 'Cookie: ...' / 多行 解析成 (name, value) 列表。"""
    text = raw.strip()
    if text[:7].lower() == "cookie:":
        text = text[7:]
    pairs: list[tuple[str, str]] = []
    for chunk in text.replace("\n", ";").split(";"):
        item = chunk.strip()
        if not item or "=" not in item:
            continue
        name, _, value = item.partition("=")
        name, value = name.strip(), value.strip()
        if name and value:
            pairs.append((name, value))
    return pairs


def _write_runtime_cookie(pairs: list[tuple[str, str]], settings: Settings, source: str) -> Path:
    """把 (name, value) 列表写成 yt-dlp 认的 Netscape cookie 文件。"""
    path = settings.workspace_root / COOKIE_FILE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Netscape HTTP Cookie File", f"# 由 bili-live-ai-summary 根据{source}生成"]
    lines += ["\t".join([COOKIE_DOMAIN, "TRUE", "/", "FALSE", "0", name, value]) for name, value in pairs]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)  # 含登录凭据，仅本人可读
    return path


def _looks_like_netscape(text: str) -> bool:
    """判断文件是否已是 Netscape cookie 格式（yt-dlp 只认这个）。"""
    head = text.lstrip()[:64].lower()
    if head.startswith("# netscape http cookie file") or head.startswith("# http cookie file"):
        return True
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        return len(line.split("\t")) == 7  # 只有数据行才有 7 列
    return False


def _cookie_file_path(cookie: str | None, settings: Settings) -> Path | None:
    """把 cookie 统一成 yt-dlp 可用的 Netscape cookie 文件路径。

    优先级：请求级 biliCookie > 服务级 B2T_COOKIE > B2T_COOKIE_FILE > workspace/cookies.txt。
    cookies.txt 里直接粘浏览器那一整串也能用——会被自动转成 Netscape 格式，
    免得踩 yt-dlp 的 "does not look like a Netscape format cookies file"。
    都没有则返回 None（匿名访问）。
    """
    raw = (cookie or "").strip() or os.getenv("B2T_COOKIE", "").strip()
    if raw:
        pairs = _normalize_cookie(raw)
        if pairs:
            source = "请求 biliCookie" if (cookie or "").strip() else "环境变量 B2T_COOKIE"
            return _write_runtime_cookie(pairs, settings, source)

    env_file = os.getenv("B2T_COOKIE_FILE", "").strip()
    fallback = Path(env_file).expanduser() if env_file else settings.workspace_root / "cookies.txt"
    if not fallback.exists():
        return None
    try:
        text = fallback.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        log.warning("读取 cookie 文件失败 %s：%s", fallback, exc)
        return None
    if _looks_like_netscape(text):
        return fallback

    pairs = _normalize_cookie(text)
    if not pairs:
        log.warning("cookie 文件 %s 既不是 Netscape 格式，也解析不出键值对，已忽略", fallback)
        return None
    log.info("cookie 文件 %s 不是 Netscape 格式，已自动转换", fallback)
    return _write_runtime_cookie(pairs, settings, "cookies.txt 原文")


def _download_error_message(
    exc: Exception, *, has_cookie: bool, has_fingerprint: bool = False
) -> str:
    """下载失败信息；按错误类型给出可操作的下一步提示。"""
    message = str(exc).strip() or exc.__class__.__name__
    lowered = message.lower()

    # 412 是 B 站风控（机房 IP / 未登录 / 缺 buvid3 指纹），与「需要会员」是两回事
    if "412" in lowered or "precondition failed" in lowered:
        if has_cookie:
            return (
                f"yt-dlp 下载失败：{message}\n"
                "提示：已带上 biliCookie 仍被拦截，说明这个出口 IP 被 B 站风控。"
                "换一个出口（家宽/手机热点）或配置代理后重试：B2T_PROXY=http://ip:port。"
            )
        if has_fingerprint:
            return (
                f"yt-dlp 下载失败：{message}\n"
                "提示：已自动补上匿名指纹（buvid3）仍被拦截，说明这个出口 IP 被 B 站风控"
                "（云服务器机房 IP 常见）。追加登录 biliCookie 有时能过，"
                "稳定方案是换出口：B2T_PROXY=http://ip:port。"
            )
        return (
            f"yt-dlp 下载失败：{message}\n"
            "提示：B 站风控拦截（412），常见于云服务器机房 IP 未登录访问。"
            "先在请求里追加 biliCookie（浏览器里 bilibili.com 的整串 Cookie）重试；"
            "若仍失败，说明出口 IP 被限制，需换出口或配置 B2T_PROXY=http://ip:port。"
        )

    needs_login = any(
        key in lowered
        for key in ("premium", "charging", "membership", "vip", "login", "auth", "403", "充电", "大会员")
    )
    if needs_login and not has_cookie:
        return (
            f"yt-dlp 下载失败：{message}\n"
            "提示：该视频可能需要登录（充电专属 / 大会员）。请在请求里追加 "
            'biliCookie 字段，值为浏览器里 bilibili.com 的 Cookie，例如 '
            '"SESSDATA=xxx; bili_jct=yyy; DedeUserID=123"。'
        )
    if needs_login:
        return f"yt-dlp 下载失败：{message}\n提示：已带上 biliCookie，可能是 Cookie 已失效（SESSDATA 过期），请重新获取。"
    return f"yt-dlp 下载失败：{message}"


def _fetch_info_light(
    source: SourceRef, *, settings: Settings, cookie: Path | None = None
) -> tuple[str | None, dict[str, Any]]:
    """已有本地文件时只抓取标题等元数据（download=False，不拉媒体流）。"""
    try:
        from yt_dlp import YoutubeDL

        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "http_headers": _http_headers(),
        }
        proxy = _proxy_option()
        if proxy is not None:
            opts["proxy"] = proxy
        if cookie is not None and cookie.exists():
            opts["cookiefile"] = str(cookie)
        else:
            # 没有登录 Cookie 时同样要带匿名指纹，否则元数据抓取也会 412
            anon_cookie = ensure_anonymous_cookie(settings)
            if anon_cookie is not None and anon_cookie.exists():
                opts["cookiefile"] = str(anon_cookie)
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(source.url or f"https://www.bilibili.com/video/{source.bv}", download=False)
            if "entries" in info and info["entries"]:
                info = info["entries"][0]
            info = ydl.sanitize_info(info)
        return info.get("title"), {
            "title": info.get("title"),
            "uploader": info.get("uploader"),
            "duration": info.get("duration"),
            "id": info.get("id"),
            "webpage_url": info.get("webpage_url") or source.url,
            "audio_only": True,
        }
    except Exception:  # noqa: BLE001 - 元数据抓取失败不阻断复用
        return None, {"id": source.bv, "audio_only": True}
