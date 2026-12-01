"""B 站 412 风控相关的下载器行为测试（请求头 / 代理 / 错误提示）。"""

from pathlib import Path

import pytest

from b2t.config import Settings
from b2t.downloaders.ytdlp import (
    DEFAULT_USER_AGENT,
    YtDlpDownloader,
    _download_error_message,
)
from b2t.models import SourceRef


def _settings(tmp_path: Path) -> Settings:
    return Settings.from_workspace(tmp_path / ".b2t")


def _source() -> SourceRef:
    return SourceRef(
        raw_input="BV1xx411c7XD",
        kind="bilibili",
        display_name="BV1xx411c7XD",
        bv="BV1xx411c7XD",
        url="https://www.bilibili.com/video/BV1xx411c7XD",
    )


def test_download_opts_carry_browser_headers(tmp_path: Path, monkeypatch) -> None:
    """默认携带 UA 与 Referer：缺这两项时 B 站会直接 412。"""
    monkeypatch.delenv("B2T_USER_AGENT", raising=False)
    opts = YtDlpDownloader()._build_ydl_opts(_source(), _settings(tmp_path))

    headers = opts["http_headers"]
    assert headers["User-Agent"] == DEFAULT_USER_AGENT
    assert headers["Referer"] == "https://www.bilibili.com/"


def test_user_agent_env_overrides_default(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("B2T_USER_AGENT", "CustomUA/1.0")
    opts = YtDlpDownloader()._build_ydl_opts(_source(), _settings(tmp_path))

    assert opts["http_headers"]["User-Agent"] == "CustomUA/1.0"


def test_proxy_disabled_by_default(tmp_path: Path, monkeypatch) -> None:
    """默认不走系统代理（代理出口常被 B 站封）。"""
    monkeypatch.delenv("B2T_PROXY", raising=False)
    monkeypatch.delenv("B2T_USE_PROXY", raising=False)
    opts = YtDlpDownloader()._build_ydl_opts(_source(), _settings(tmp_path))

    assert opts["proxy"] == ""


def test_explicit_proxy_env_is_used(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("B2T_PROXY", "http://127.0.0.1:1080")
    opts = YtDlpDownloader()._build_ydl_opts(_source(), _settings(tmp_path))

    assert opts["proxy"] == "http://127.0.0.1:1080"


def test_system_proxy_available_when_opted_in(tmp_path: Path, monkeypatch) -> None:
    """B2T_USE_PROXY=1 时不写 proxy 键，交给 yt-dlp 读系统/环境代理。"""
    monkeypatch.delenv("B2T_PROXY", raising=False)
    monkeypatch.setenv("B2T_USE_PROXY", "1")
    opts = YtDlpDownloader()._build_ydl_opts(_source(), _settings(tmp_path))

    assert "proxy" not in opts


def test_412_error_mentions_risk_control_and_cookie() -> None:
    message = _download_error_message(
        RuntimeError("Unable to download webpage: HTTP Error 412: Precondition Failed"),
        has_cookie=False,
    )

    assert "412" in message
    assert "biliCookie" in message
    assert "B2T_PROXY" in message


def test_412_error_with_cookie_points_to_ip_block() -> None:
    message = _download_error_message(
        RuntimeError("HTTP Error 412: Precondition Failed"), has_cookie=True
    )

    assert "出口 IP" in message
    assert "已带上 biliCookie" in message  # 说明 cookie 已生效，问题在 IP
    assert "追加" not in message  # 不再让人重复加 cookie


def test_non_412_errors_keep_plain_message() -> None:
    message = _download_error_message(RuntimeError("connection reset"), has_cookie=False)

    assert message == "yt-dlp 下载失败：connection reset"


class _Ydl412:
    """模拟 yt-dlp：构造后 extract_info 一律抛 412，用于验证错误提示分支。"""

    last_opts: dict = {}

    def __init__(self, opts: dict) -> None:
        type(self).last_opts = opts

    def __enter__(self) -> "_Ydl412":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False

    def extract_info(self, url: str, download: bool = True) -> dict:
        raise RuntimeError("Unable to download webpage: HTTP Error 412: Precondition Failed")


def test_cookie_file_counts_as_having_cookie(tmp_path: Path, monkeypatch) -> None:
    """workspace/cookies.txt 已存在时，不能再提示「追加 biliCookie」——那是误判。"""
    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _Ydl412)
    monkeypatch.delenv("B2T_COOKIE_FILE", raising=False)
    monkeypatch.delenv("B2T_COOKIE", raising=False)
    settings = _settings(tmp_path)
    settings.ensure_directories()
    (settings.workspace_root / "cookies.txt").write_text(
        "# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t0\tbuvid3\tX\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError) as excinfo:
        YtDlpDownloader().download(_source(), settings)

    message = str(excinfo.value)
    assert "已带上 biliCookie" in message
    assert "追加" not in message


def test_anonymous_cookie_written_from_fingerprint(tmp_path: Path, monkeypatch) -> None:
    """拿不到登录 Cookie 时，自动落一份带 buvid3 的匿名 cookie（Netscape 格式）。"""
    import b2t.downloaders.ytdlp as mod

    monkeypatch.setattr(
        mod, "_fetch_fingerprint", lambda timeout=10.0: {"b_3": "BUV3-TEST", "b_4": "BUV4-TEST"}
    )
    settings = _settings(tmp_path)

    path = mod.ensure_anonymous_cookie(settings)

    assert path is not None and path.exists()
    content = path.read_text(encoding="utf-8")
    assert content.startswith("# Netscape HTTP Cookie File")
    assert "\tbuvid3\tBUV3-TEST" in content
    assert "\tbuvid4\tBUV4-TEST" in content
    assert path == settings.workspace_root / mod.ANON_COOKIE_FILE_NAME


def test_anonymous_cookie_is_cached(tmp_path: Path, monkeypatch) -> None:
    """同一份指纹在 TTL 内复用，不再重复请求 spi 接口。"""
    import b2t.downloaders.ytdlp as mod

    calls: list[int] = []

    def _fake(timeout: float = 10.0) -> dict[str, str]:
        calls.append(1)
        return {"b_3": "BUV3"}

    monkeypatch.setattr(mod, "_fetch_fingerprint", _fake)
    settings = _settings(tmp_path)

    mod.ensure_anonymous_cookie(settings)
    mod.ensure_anonymous_cookie(settings)

    assert len(calls) == 1


def test_anonymous_cookie_can_be_disabled(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("B2T_ANON_COOKIE", "0")
    import b2t.downloaders.ytdlp as mod

    assert mod.ensure_anonymous_cookie(_settings(tmp_path)) is None


def test_download_attaches_fingerprint_cookie(tmp_path: Path, monkeypatch) -> None:
    """无登录 Cookie 时下发指纹，且报错文案要说明「已自动补指纹」。"""
    import yt_dlp
    import b2t.downloaders.ytdlp as mod

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _Ydl412)
    monkeypatch.setattr(mod, "_fetch_fingerprint", lambda timeout=10.0: {"b_3": "BUV3"})
    monkeypatch.delenv("B2T_COOKIE_FILE", raising=False)
    monkeypatch.delenv("B2T_COOKIE", raising=False)
    monkeypatch.delenv("B2T_ANON_COOKIE", raising=False)
    settings = _settings(tmp_path)
    settings.ensure_directories()

    with pytest.raises(RuntimeError) as excinfo:
        YtDlpDownloader().download(_source(), settings)

    cookiefile = _Ydl412.last_opts.get("cookiefile", "")
    assert cookiefile.endswith(mod.ANON_COOKIE_FILE_NAME)
    message = str(excinfo.value)
    assert "已自动补上匿名指纹" in message
    assert "B2T_PROXY" in message


def test_fingerprint_failure_falls_back_to_plain_request(tmp_path: Path, monkeypatch) -> None:
    """spi 取不到时不阻断下载，只是退回裸请求，提示仍是「加 biliCookie」。"""
    import yt_dlp
    import b2t.downloaders.ytdlp as mod

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _Ydl412)
    monkeypatch.setattr(mod, "_fetch_fingerprint", lambda timeout=10.0: {})
    monkeypatch.delenv("B2T_COOKIE_FILE", raising=False)
    monkeypatch.delenv("B2T_COOKIE", raising=False)
    monkeypatch.delenv("B2T_ANON_COOKIE", raising=False)
    settings = _settings(tmp_path)
    settings.ensure_directories()

    with pytest.raises(RuntimeError) as excinfo:
        YtDlpDownloader().download(_source(), settings)

    assert "cookiefile" not in _Ydl412.last_opts
    assert "biliCookie" in str(excinfo.value)

