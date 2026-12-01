from __future__ import annotations

import json
from pathlib import Path

import pytest

from b2t.config import Settings
from b2t.downloaders import ytdlp as ytdlp_mod
from b2t.downloaders.base import Downloader
from b2t.downloaders.ytdlp import YtDlpDownloader, _find_cached_download
from b2t.insight import run_insight
from b2t.models import DownloadResult, SourceRef
from b2t.pipeline import B2TPipeline
from b2t.transcribers.base import Transcriber
from b2t.user_config import AppConfig


def _make_settings(tmp_path: Path) -> Settings:
    settings = Settings.from_workspace(tmp_path / ".b2t")
    settings.ensure_directories()
    return settings


def _bv_source() -> SourceRef:
    return SourceRef(
        raw_input="https://www.bilibili.com/video/BV1abc411c7X",
        kind="bilibili",
        display_name="BV1abc411c7X",
        url="https://www.bilibili.com/video/BV1abc411c7X",
        bv="BV1abc411c7X",
    )


class RecordingTranscriber(Transcriber):
    name = "fake-recorder"

    def __init__(self) -> None:
        self.calls: list[Path] = []

    def transcribe(self, audio_path: Path, *, prompt: str | None = None, progress=None) -> dict[str, str]:
        self.calls.append(audio_path)
        assert audio_path.exists()
        return {"text": "fresh transcript", "language": "zh", "model": "small"}


class FakeDownloader(Downloader):
    name = "fake"

    def __init__(self, video_path: Path) -> None:
        self.video_path = video_path

    def download(
        self, source: SourceRef, settings: Settings, *, progress=None, cookie: str | None = None
    ) -> DownloadResult:
        return DownloadResult(
            source=source,
            video_path=self.video_path,
            title="【直播回放】聊聊天",
            metadata={"title": "【直播回放】聊聊天"},
        )


def test_find_cached_download_matches_bv(tmp_path: Path) -> None:
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    assert _find_cached_download(_bv_source(), downloads) is None

    media = downloads / "BV1abc411c7X.m4a"
    media.write_bytes(b"audio")
    found = _find_cached_download(_bv_source(), downloads)
    assert found == media

    # 空文件不算有效缓存
    media.write_bytes(b"")
    assert _find_cached_download(_bv_source(), downloads) is None


def test_ytdlp_reuses_cached_download(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    media = settings.downloads_dir / "BV1abc411c7X.m4a"
    media.write_bytes(b"audio")

    monkeypatch.setattr(
        ytdlp_mod,
        "_fetch_info_light",
        lambda source, settings=None, cookie=None: (
            "复用标题",
            {"id": source.bv, "webpage_url": source.url},
        ),
    )

    result = YtDlpDownloader().download(_bv_source(), settings)
    assert result.video_path == media
    assert result.title == "复用标题"
    assert result.metadata["reused_download"] is True


def test_pipeline_reuses_existing_transcript(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("B2T_REUSE_CACHE", raising=False)
    monkeypatch.delenv("B2T_INSIGHT", raising=False)
    settings = _make_settings(tmp_path)
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")

    transcript = settings.transcripts_original_dir / "BV1abc411c7X-直播回放-聊聊天-20261027-000000.txt"
    transcript.write_text("cached transcript\n", encoding="utf-8")

    transcriber = RecordingTranscriber()
    pipeline = B2TPipeline(settings=settings, downloader=FakeDownloader(video_path), transcriber=transcriber)
    result = pipeline.transcribe(
        "https://www.bilibili.com/video/BV1abc411c7X",
        source_meta={"title": "【直播回放】聊聊天", "publish_time": "2026-10-27"},
    )

    assert transcriber.calls == []  # 不再调转写引擎
    assert result.transcript_path == transcript
    assert result.text == "cached transcript"


def test_pipeline_reuses_existing_wav_without_ffmpeg(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("B2T_REUSE_CACHE", raising=False)
    monkeypatch.delenv("B2T_INSIGHT", raising=False)
    settings = _make_settings(tmp_path)
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")

    audio = settings.audio_dir / "BV1abc411c7X.wav"
    audio.write_bytes(b"wav-bytes")

    # 复用生效时不会走到 ffmpeg；找不到 ffmpeg 会抛错，作为复用失败的哨兵
    monkeypatch.setattr("b2t.pipeline.find_ffmpeg", lambda: None)
    transcriber = RecordingTranscriber()
    pipeline = B2TPipeline(settings=settings, downloader=FakeDownloader(video_path), transcriber=transcriber)
    result = pipeline.transcribe(
        "https://www.bilibili.com/video/BV1abc411c7X",
        source_meta={"title": "【直播回放】聊聊天", "publish_time": "2026-10-27"},
    )

    assert transcriber.calls == [audio]
    assert result.text == "fresh transcript"


def test_pipeline_reuse_disabled_forces_rerun(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("B2T_REUSE_CACHE", "0")
    monkeypatch.delenv("B2T_INSIGHT", raising=False)
    settings = _make_settings(tmp_path)
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")

    transcript = settings.transcripts_original_dir / "BV1abc411c7X-直播回放-聊聊天-20261027-000000.txt"
    transcript.write_text("cached transcript\n", encoding="utf-8")

    audio = settings.audio_dir / "BV1abc411c7X.wav"
    audio.write_bytes(b"wav-bytes")
    monkeypatch.setattr("b2t.pipeline.find_ffmpeg", lambda: None)

    transcriber = RecordingTranscriber()
    pipeline = B2TPipeline(settings=settings, downloader=FakeDownloader(video_path), transcriber=transcriber)
    # 复用关闭：转写稿不会被复用 → 会尝试调转写引擎；wav 也不会复用 → ffmpeg 缺失报错先触发
    with pytest.raises(RuntimeError, match="ffmpeg"):
        pipeline.transcribe(
            "https://www.bilibili.com/video/BV1abc411c7X",
            source_meta={"title": "【直播回放】聊聊天", "publish_time": "2026-10-27"},
        )
    assert transcriber.calls == []


def _seed_insight_artifacts(settings: Settings, *, pushed: bool | None) -> Path:
    transcript = settings.transcripts_original_dir / "demo-20261027-000000.txt"
    transcript.write_text("测试转写稿", encoding="utf-8")
    payload = {
        "source": str(transcript),
        "model": "m1",
        "title": "旧标题",
        "uploader": "UP",
        "meta": ["2026-10-27", "周二", "m1"],
        "report": "### 摘要\n旧报告",
    }
    if pushed is not None:
        payload["pushed_dingtalk"] = pushed
    (settings.insights_dir / "2026-10-27-000000.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    (settings.insights_dir / "2026-10-27-000000.png").write_bytes(b"png")
    return transcript


def _insight_cfg(settings: Settings):
    """机器人配置已移到 .b2t/conf.py，这里只关心 LLM 字段。"""
    cfg = AppConfig.load(settings).insight
    cfg.llm_base_url = "https://llm.example.com/v1/chat/completions"
    cfg.llm_api_key = "k"
    cfg.llm_model = "m"
    return cfg


def test_insight_reuses_cached_artifacts_without_model_call(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("B2T_REUSE_CACHE", raising=False)
    monkeypatch.delenv("B2T_DING_PUSH", raising=False)
    settings = _make_settings(tmp_path)
    transcript = _seed_insight_artifacts(settings, pushed=True)
    cfg = _insight_cfg(settings)

    def _boom(*a, **k):  # 模型不应被再次调用
        raise AssertionError("chat_report should not be called on reuse")

    pushed: list[tuple] = []
    monkeypatch.setattr("b2t.insight.chat_report", _boom)
    monkeypatch.setattr("b2t.insight.is_configured", lambda *a, **k: True)
    monkeypatch.setattr("b2t.insight.push_notification", lambda msg, **k: pushed.append(msg))

    result = run_insight(transcript, cfg=cfg, settings=settings)

    assert result.report == "### 摘要\n旧报告"
    assert result.model == "m1"
    assert result.pushed_dingtalk is False
    assert pushed == []  # 已推送过，不再重复发钉钉


def test_insight_reuse_repushes_only_when_never_pushed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("B2T_REUSE_CACHE", raising=False)
    monkeypatch.delenv("B2T_DING_PUSH", raising=False)
    settings = _make_settings(tmp_path)
    transcript = _seed_insight_artifacts(settings, pushed=False)
    cfg = _insight_cfg(settings)

    monkeypatch.setattr(
        "b2t.insight.chat_report",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no model call")),
    )
    pushed: list[tuple] = []
    monkeypatch.setattr("b2t.insight.is_configured", lambda *a, **k: True)
    monkeypatch.setattr("b2t.insight.push_notification", lambda msg, **k: pushed.append(msg))

    result = run_insight(transcript, cfg=cfg, settings=settings)

    assert len(pushed) == 1  # 从未推送成功过 → 补推一次
    assert result.pushed_dingtalk is True
    payload = json.loads((settings.insights_dir / "2026-10-27-000000.json").read_text(encoding="utf-8"))
    assert payload["pushed_dingtalk"] is True


def test_insight_reuse_disabled_by_env_regenerates(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("B2T_REUSE_CACHE", "0")
    monkeypatch.delenv("B2T_DING_PUSH", raising=False)
    settings = _make_settings(tmp_path)
    transcript = _seed_insight_artifacts(settings, pushed=True)
    cfg = _insight_cfg(settings)

    calls: list[str] = []
    monkeypatch.setattr("b2t.insight.chat_report", lambda prompt, *, effective: (calls.append("x"), "### 摘要\n新报告", "m2")[1:])
    monkeypatch.setattr("b2t.insight.is_configured", lambda *a, **k: True)
    monkeypatch.setattr("b2t.insight.push_notification", lambda msg, **k: None)

    result = run_insight(transcript, cfg=cfg, settings=settings)

    assert calls == ["x"]  # 复用关闭：重新调模型
    assert result.report == "### 摘要\n新报告"
    payload = json.loads((settings.insights_dir / "2026-10-27-000000.json").read_text(encoding="utf-8"))
    assert payload["report"] == "### 摘要\n新报告"
    assert payload["pushed_dingtalk"] is True  # mock 的推送视为成功，flag 记 True 供下次去重


def test_pipeline_dedups_by_bv_even_if_title_changed(tmp_path: Path, monkeypatch) -> None:
    """同 BV 之前跑过：即使这次传的标题/时间不同，也按 BV 命中旧转写稿直接复用。"""
    monkeypatch.delenv("B2T_REUSE_CACHE", raising=False)
    monkeypatch.delenv("B2T_INSIGHT", raising=False)
    settings = _make_settings(tmp_path)
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")

    old_transcript = settings.transcripts_original_dir / "BV1abc411c7X-旧标题-20261028-220000.txt"
    old_transcript.write_text("old run\n", encoding="utf-8")
    old_meta = {
        "source": {"bv": "BV1abc411c7X"},
        "publish_time": "2026-10-28T22:00:00",
        "monitor": {"title": "旧标题"},
    }
    (settings.metadata_dir / "BV1abc411c7X-旧标题-20261028-220000.json").write_text(
        json.dumps(old_meta, ensure_ascii=False), encoding="utf-8"
    )

    transcriber = RecordingTranscriber()

    class BoomDownloader(FakeDownloader):
        def download(self, source, settings, *, progress=None, cookie=None):  # noqa: ANN001, ANN003
            raise AssertionError("命中 BV 缓存后不应再下载")

    pipeline = B2TPipeline(settings=settings, downloader=BoomDownloader(video_path), transcriber=transcriber)
    # 这次传了完全不同的标题、且不传时间，仍应按 BV 复用
    result = pipeline.transcribe(
        "https://www.bilibili.com/video/BV1abc411c7X",
        source_meta={"title": "【直播回放】全新标题 2026年10月29日20点场"},
    )

    assert result.transcript_path == old_transcript
    assert result.text == "old run"
    assert transcriber.calls == []
