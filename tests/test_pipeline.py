from pathlib import Path

from b2t.config import Settings
from b2t.downloaders.base import Downloader
from b2t.models import DownloadResult, SourceRef
from b2t.pipeline import B2TPipeline, _parse_ffmpeg_progress_seconds
from b2t.transcribers.base import Transcriber


class FakeDownloader(Downloader):
    name = "fake"

    def __init__(self, video_path: Path, title: str = "demo-title") -> None:
        self.video_path = video_path
        self.title = title

    def download(
        self, source: SourceRef, settings: Settings, *, progress=None, cookie: str | None = None
    ) -> DownloadResult:
        return DownloadResult(
            source=source,
            video_path=self.video_path,
            title=self.title,
            metadata={"title": self.title},
        )


class FakeTranscriber(Transcriber):
    name = "fake-whisper"

    def transcribe(self, audio_path: Path, *, prompt: str | None = None, progress=None) -> dict[str, str]:
        assert audio_path.exists()
        return {
            "text": "hello from b2t",
            "language": "zh",
            "model": "small",
        }


class PipelineUnderTest(B2TPipeline):
    def _extract_audio(self, video_path: Path, stem: str, progress=None) -> Path:
        audio_path = self.settings.audio_dir / f"{stem}.wav"
        audio_path.parent.mkdir(parents=True, exist_ok=True)
        audio_path.write_bytes(b"wav")
        return audio_path


def test_pipeline_transcribes_bilibili_source(tmp_path: Path) -> None:
    settings = Settings.from_workspace(tmp_path / ".b2t")
    settings.ensure_directories()
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")

    pipeline = PipelineUnderTest(
        settings=settings,
        downloader=FakeDownloader(video_path),
        transcriber=FakeTranscriber(),
    )

    result = pipeline.transcribe("BV1xx411c7XD")
    assert result.text == "hello from b2t"
    assert result.transcript_path.exists()
    assert result.metadata_path.exists()
    assert result.video_path == video_path


def test_pipeline_respects_custom_output_file(tmp_path: Path) -> None:
    settings = Settings.from_workspace(tmp_path / ".b2t")
    settings.ensure_directories()
    audio_path = tmp_path / "input.wav"
    audio_path.write_bytes(b"wav")
    output_path = tmp_path / "custom-result"

    pipeline = PipelineUnderTest(
        settings=settings,
        downloader=FakeDownloader(tmp_path / "unused.mp4"),
        transcriber=FakeTranscriber(),
    )

    result = pipeline.transcribe(str(audio_path), output=output_path)
    assert result.transcript_path == output_path.with_suffix(".txt")
    assert result.transcript_path.exists()


def test_parse_ffmpeg_progress_seconds_supports_us_and_ms() -> None:
    assert _parse_ffmpeg_progress_seconds("out_time_ms=2500000") == 2.5
    assert _parse_ffmpeg_progress_seconds("out_time_us=4000000") == 4.0
    assert _parse_ffmpeg_progress_seconds("progress=continue") is None


def test_pipeline_uses_monitor_meta_for_title_and_date(tmp_path: Path) -> None:
    """监控程序预传的 title/publish_time 决定产物命名；元数据原样存档。"""
    settings = Settings.from_workspace(tmp_path / ".b2t")
    settings.ensure_directories()
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")

    pipeline = PipelineUnderTest(
        settings=settings,
        downloader=FakeDownloader(video_path),
        transcriber=FakeTranscriber(),
    )

    result = pipeline.transcribe(
        "https://www.bilibili.com/video/BV1hLxu65Eci",
        source_meta={
            "title": "【直播回放】聊聊天",
            "publish_time": "2026-10-27",
            "uploader": "笨笨的韭菜",
            "mid": "517323457",
        },
    )

    # 标题用监控传来的（覆盖下载器抓到的 demo-title），日期用发布日而非当前时间
    # safe_stem 会把【】/空格规范化成 -；产物命名带 BV 前缀便于判重
    assert result.transcript_path.name.startswith("BV1hLxu65Eci-直播回放-聊聊天-20261027-")
    assert result.metadata["monitor"]["uploader"] == "笨笨的韭菜"
    assert result.metadata["monitor"]["mid"] == "517323457"


def test_pipeline_falls_back_to_downloader_title_without_meta(tmp_path: Path) -> None:
    """没传监控元数据时行为不变：用下载器标题 + 当前时间命名。"""
    settings = Settings.from_workspace(tmp_path / ".b2t")
    settings.ensure_directories()

    pipeline = PipelineUnderTest(
        settings=settings,
        downloader=FakeDownloader(tmp_path / "video.mp4"),
        transcriber=FakeTranscriber(),
    )

    result = pipeline.transcribe("BV1xx411c7XD")
    assert result.transcript_path.name.startswith("BV1xx411c7XD-demo-title-")
    assert result.metadata["monitor"] is None


def test_pipeline_extracts_publish_time_from_live_replay_title(tmp_path: Path) -> None:
    """没传 title 时用下载器解析出的标题；【直播回放】标题最后一段用来命名。"""
    settings = Settings.from_workspace(tmp_path / ".b2t")
    settings.ensure_directories()

    pipeline = PipelineUnderTest(
        settings=settings,
        downloader=FakeDownloader(tmp_path / "video.mp4", title="【直播回放】聊聊天 2026年10月30日22点场"),
        transcriber=FakeTranscriber(),
    )

    result = pipeline.transcribe("BV1hLxu65Eci")
    assert "20261030-220000" in result.transcript_path.name
    assert result.metadata["publish_time"] == "2026-10-30T22:00:00"


def test_pipeline_ignores_date_in_non_live_replay_title(tmp_path: Path) -> None:
    """非【直播回放】标题不截取时间，避免普通视频误判发布时刻。"""
    settings = Settings.from_workspace(tmp_path / ".b2t")
    settings.ensure_directories()

    pipeline = PipelineUnderTest(
        settings=settings,
        downloader=FakeDownloader(tmp_path / "video.mp4", title="普通视频 2026-10-30"),
        transcriber=FakeTranscriber(),
    )

    result = pipeline.transcribe("BV1xx411c7XD")
    assert result.metadata["publish_time"] is None


def test_parse_publish_time_accepts_common_formats() -> None:
    from b2t.pipeline import _parse_publish_time

    assert _parse_publish_time("2026-10-27") is not None
    assert _parse_publish_time("2026/10/27") is not None
    assert _parse_publish_time("2026-10-27 22:00:00") is not None
    assert _parse_publish_time("") is None
    assert _parse_publish_time("not-a-date") is None
