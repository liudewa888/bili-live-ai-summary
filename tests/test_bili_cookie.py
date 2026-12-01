"""biliCookie（充电专属/大会员视频需要登录）相关测试。

覆盖：cookie 串解析 → Netscape cookie 文件生成 → yt-dlp 选项注入 →
请求入口透传到 pipeline → 不泄漏进 metadata。
"""

from __future__ import annotations

import os
from pathlib import Path

from b2t.config import Settings
from b2t.downloaders.base import Downloader
from b2t.downloaders.ytdlp import (
    COOKIE_FILE_NAME,
    YtDlpDownloader,
    _cookie_file_path,
    _download_error_message,
    _find_cached_download,
    _normalize_cookie,
)
from b2t.models import DownloadResult, SourceRef
from b2t.pipeline import B2TPipeline
from b2t.transcribers.base import Transcriber
from b2t.web import TranscribeTaskRequest

COOKIE_TEXT = "SESSDATA=abc123; bili_jct=def456; DedeUserID=987654"


def _settings(tmp_path: Path) -> Settings:
    settings = Settings.from_workspace(tmp_path / ".b2t")
    settings.ensure_directories()
    return settings


def _source() -> SourceRef:
    return SourceRef(
        raw_input="https://www.bilibili.com/video/BV1hLxu65Eci",
        kind="bilibili",
        display_name="BV1hLxu65Eci",
        url="https://www.bilibili.com/video/BV1hLxu65Eci",
        bv="BV1hLxu65Eci",
    )


def test_normalize_cookie_parses_common_formats() -> None:
    expected = [("SESSDATA", "abc123"), ("bili_jct", "def456"), ("DedeUserID", "987654")]
    assert _normalize_cookie(COOKIE_TEXT) == expected
    # 带 Cookie: 前缀
    assert _normalize_cookie(f"Cookie: {COOKIE_TEXT}") == expected
    # 多行写法 + 结尾多余分号/空白
    assert _normalize_cookie("SESSDATA=abc123;\nbili_jct=def456;\nDedeUserID=987654;") == expected
    # 没有等号的片段被忽略
    assert _normalize_cookie("SESSDATA=abc123; garbage; bili_jct=def456") == [
        ("SESSDATA", "abc123"),
        ("bili_jct", "def456"),
    ]


def test_cookie_file_written_in_netscape_format(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    path = _cookie_file_path(COOKIE_TEXT, settings)

    assert path is not None and path.is_file()
    assert path.name == COOKIE_FILE_NAME
    content = path.read_text(encoding="utf-8")
    assert content.startswith("# Netscape HTTP Cookie File")
    assert ".bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\tabc123" in content
    assert "bili_jct\tdef456" in content
    if os.name == "posix":
        assert (path.stat().st_mode & 0o777) == 0o600  # 含凭据，仅本人可读


def test_cookie_file_falls_back_to_workspace_cookies_txt(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("B2T_COOKIE", raising=False)
    settings = _settings(tmp_path)
    # 没传 cookie 且没有 cookies.txt → None（匿名）
    assert _cookie_file_path(None, settings) is None
    assert _cookie_file_path("   ", settings) is None

    cookie_txt = settings.workspace_root / "cookies.txt"
    cookie_txt.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    assert _cookie_file_path(None, settings) == cookie_txt


def test_service_level_cookie_env_is_used(tmp_path: Path, monkeypatch) -> None:
    """服务级 B2T_COOKIE：不用改监控载荷，重启容器即对整个服务生效。"""
    monkeypatch.setenv("B2T_COOKIE", COOKIE_TEXT)
    settings = _settings(tmp_path)

    path = _cookie_file_path(None, settings)

    assert path is not None and path.is_file()
    content = path.read_text(encoding="utf-8")
    assert ".bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\tabc123" in content
    assert "环境变量 B2T_COOKIE" in content


def test_request_cookie_wins_over_service_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("B2T_COOKIE", "SESSDATA=from_env")
    settings = _settings(tmp_path)

    path = _cookie_file_path("SESSDATA=from_request", settings)

    content = (path or Path("/nonexistent")).read_text(encoding="utf-8")
    assert "SESSDATA\tfrom_request" in content
    assert "from_env" not in content


def test_raw_cookie_in_cookies_txt_is_converted(tmp_path: Path, monkeypatch) -> None:
    """cookies.txt 里直接粘浏览器那串也要能用，别让 yt-dlp 报 Netscape 格式错误。"""
    monkeypatch.delenv("B2T_COOKIE", raising=False)
    monkeypatch.delenv("B2T_COOKIE_FILE", raising=False)
    settings = _settings(tmp_path)
    (settings.workspace_root / "cookies.txt").write_text(COOKIE_TEXT, encoding="utf-8")

    path = _cookie_file_path(None, settings)

    assert path is not None and path.name == COOKIE_FILE_NAME
    content = path.read_text(encoding="utf-8")
    assert content.startswith("# Netscape HTTP Cookie File")
    assert ".bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\tabc123" in content
    assert "cookies.txt 原文" in content


def test_netscape_cookies_txt_is_used_as_is(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("B2T_COOKIE", raising=False)
    monkeypatch.delenv("B2T_COOKIE_FILE", raising=False)
    settings = _settings(tmp_path)
    native = settings.workspace_root / "cookies.txt"
    native.write_text(
        "# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\tabc\n",
        encoding="utf-8",
    )

    assert _cookie_file_path(None, settings) == native


def test_unparseable_cookie_file_is_ignored(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("B2T_COOKIE", raising=False)
    monkeypatch.delenv("B2T_COOKIE_FILE", raising=False)
    settings = _settings(tmp_path)
    (settings.workspace_root / "cookies.txt").write_text("这不是 cookie\n", encoding="utf-8")

    assert _cookie_file_path(None, settings) is None


def test_ydl_opts_inject_cookiefile(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    downloader = YtDlpDownloader()

    opts = downloader._build_ydl_opts(_source(), settings, cookie=COOKIE_TEXT)
    assert opts["cookiefile"].endswith(COOKIE_FILE_NAME)
    assert Path(opts["cookiefile"]).is_file()

    # 不传 cookie、也无 cookies.txt → 不带 cookiefile
    settings2 = _settings(tmp_path / "second")
    opts2 = downloader._build_ydl_opts(_source(), settings2)
    assert "cookiefile" not in opts2


def test_download_error_message_hints_cookie_when_missing() -> None:
    message = _download_error_message(RuntimeError("This video is for premium members only"), has_cookie=False)
    assert "biliCookie" in message

    with_cookie = _download_error_message(RuntimeError("This video is for premium members only"), has_cookie=True)
    assert "已带上 biliCookie" in with_cookie and "失效" in with_cookie

    plain = _download_error_message(RuntimeError("connection reset"), has_cookie=False)
    assert "biliCookie" not in plain


def test_cached_download_ignores_partial_files(tmp_path: Path) -> None:
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    (downloads / "BV1hLxu65Eci.m4a.part").write_bytes(b"partial")

    assert _find_cached_download(_source(), downloads) is None

    (downloads / "BV1hLxu65Eci.m4a").write_bytes(b"audio")
    assert _find_cached_download(_source(), downloads) == downloads / "BV1hLxu65Eci.m4a"


class RecordingDownloader(Downloader):
    name = "recorder"

    def __init__(self) -> None:
        self.cookies: list[str | None] = []

    def download(
        self, source: SourceRef, settings: Settings, *, progress=None, cookie: str | None = None
    ) -> DownloadResult:
        self.cookies.append(cookie)
        video = settings.workspace_root / "video.mp4"
        video.write_bytes(b"video")
        return DownloadResult(source=source, video_path=video, title="demo", metadata={"title": "demo"})


class NoopTranscriber(Transcriber):
    name = "noop"

    def transcribe(self, audio_path: Path, *, prompt: str | None = None, progress=None) -> dict[str, str]:
        return {"text": "demo text", "language": "zh", "model": "small"}


class NoFFmpegPipeline(B2TPipeline):
    def _extract_audio(self, video_path: Path, stem: str, progress=None) -> Path:
        audio = self.settings.audio_dir / f"{stem}.wav"
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"wav")
        return audio


def test_pipeline_passes_cookie_to_downloader(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("B2T_REUSE_CACHE", raising=False)
    monkeypatch.setenv("B2T_INSIGHT", "0")
    settings = _settings(tmp_path)
    downloader = RecordingDownloader()
    pipeline = NoFFmpegPipeline(settings=settings, downloader=downloader, transcriber=NoopTranscriber())

    pipeline.transcribe("https://www.bilibili.com/video/BV1hLxu65Eci", cookie=COOKIE_TEXT)
    # 换一个 BV，避免命中上一轮的转写稿缓存而跳过下载
    pipeline.transcribe("https://www.bilibili.com/video/BV1xx411c7XD", cookie=None)

    assert downloader.cookies == [COOKIE_TEXT, None]


def test_cookie_never_written_into_metadata(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("B2T_REUSE_CACHE", raising=False)
    monkeypatch.setenv("B2T_INSIGHT", "0")
    settings = _settings(tmp_path)
    downloader = RecordingDownloader()
    pipeline = NoFFmpegPipeline(settings=settings, downloader=downloader, transcriber=NoopTranscriber())

    result = pipeline.transcribe(
        "https://www.bilibili.com/video/BV1hLxu65Eci",
        source_meta={"title": "【直播回放】聊聊天", "publish_time": "2026-10-27"},
        cookie=COOKIE_TEXT,
    )

    metadata_text = result.metadata_path.read_text(encoding="utf-8")
    assert "SESSDATA" not in metadata_text
    assert "SESSDATA" not in str(result.metadata)


def test_transcribe_request_resolves_bili_cookie() -> None:
    request = TranscribeTaskRequest(
        link="https://www.bilibili.com/video/BV1hLxu65Eci",
        biliCookie=COOKIE_TEXT,
        bvid="BV1hLxu65Eci",
    )
    assert request.resolve_cookie() == COOKIE_TEXT
    # Cookie 混在监控元数据里会泄漏到 metadata，必须被排除
    assert "biliCookie" not in request.monitor_meta()
    assert "bili_cookie" not in request.monitor_meta()

    assert TranscribeTaskRequest(link="x").resolve_cookie() is None
    assert TranscribeTaskRequest(link="x", biliCookie="Cookie: SESSDATA=1").resolve_cookie() == "SESSDATA=1"
