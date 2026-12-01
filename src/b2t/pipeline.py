from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from b2t.binaries import find_ffmpeg, find_ffprobe
from b2t.config import Settings
from b2t.downloaders.base import Downloader
from b2t.inputs import parse_source, safe_stem
from b2t.models import DownloadResult, TranscriptResult
from b2t.progress import ProgressReporter
from b2t.publish import is_live_replay, parse_publish_datetime
from b2t.transcribers.base import Transcriber


class B2TPipeline:
    def __init__(
        self,
        *,
        settings: Settings,
        downloader: Downloader,
        transcriber: Transcriber,
    ) -> None:
        self.settings = settings
        self.downloader = downloader
        self.transcriber = transcriber

    def transcribe(
        self,
        source_input: str,
        *,
        prompt: str | None = None,
        output: Path | None = None,
        progress: ProgressReporter | None = None,
        source_meta: dict[str, str] | None = None,
        cookie: str | None = None,
    ) -> TranscriptResult:
        """转写一条来源。

        source_meta：外部程序（如 UP 动态监控）预传的元数据，可含
        title / publish_time / uploader / mid / link。title 优先于下载器
        抓到的标题；publish_time 用于产物命名，避免拿当前时间冒充发布日期。
        cookie：B 站登录 Cookie（充电专属/大会员视频需要），只用于下载阶段，
        不会写入 metadata 或日志。
        """
        self.settings.ensure_directories()
        if progress is not None:
            progress.running("preparing", message="preparing")
        source = parse_source(source_input)
        downloaded: DownloadResult | None = None
        meta_title = (source_meta or {}).get("title", "").strip()
        publish_stamp = _parse_publish_time((source_meta or {}).get("publish_time", ""))
        if publish_stamp is None and meta_title:
            # 监控程序不传 time 时，从固定格式的标题里取发布时刻
            publish_stamp = _parse_publish_time(meta_title)

        # 以 BV 号为主键判重：同 BV 的转写稿已存在 → 全流程短路，连下载都不用
        cached_transcript = (
            _find_cached_transcript(source.bv, self.settings.transcripts_original_dir)
            if (_reuse_enabled() and source.bv and output is None)
            else None
        )
        if cached_transcript is not None:
            return self._rebuild_from_cached_transcript(source, cached_transcript, progress=progress)

        if source.kind == "bilibili":
            downloaded = self.downloader.download(
                source, self.settings, progress=progress, cookie=cookie
            )
            base_name = meta_title or downloaded.title or source.display_name
            # 音频以 BV 命名（无 BV 才用标题），标题变动也不影响复用
            audio_path = self._extract_audio(
                downloaded.video_path,
                source.bv or safe_stem(base_name),
                progress=progress,
            )
            video_path = downloaded.video_path
        elif source.kind == "video":
            assert source.path is not None
            audio_path = self._extract_audio(source.path, safe_stem(source.display_name), progress=progress)
            base_name = source.display_name
            video_path = source.path
        else:
            assert source.path is not None
            audio_path = source.path
            base_name = source.display_name
            video_path = None

        if publish_stamp is None and is_live_replay(base_name):
            # 没传 title 时用下载器/文件名解析出的标题；【直播回放】标题最后一段即发布时间
            publish_stamp = _parse_publish_time(base_name)
        if publish_stamp is None and _reuse_enabled() and source.bv:
            # 同一视频之前跑过：沿用上次的发布时刻，保证转写稿命名稳定可复用
            publish_stamp = _lookup_cached_publish_time(source.bv, self.settings.metadata_dir)

        default_transcript_path = (
            None if output is not None
            else self._resolve_output_path(base_name, None, stamp=publish_stamp, bv=source.bv)
        )
        transcription = self._transcribe_with_reuse(
            audio_path, prompt=prompt, progress=progress,
            base_name=base_name, output=output, publish_stamp=publish_stamp,
            default_path=default_transcript_path,
        )
        text = transcription.get("text", "").strip()
        if not text:
            raise RuntimeError("transcriber returned an empty transcript")

        if progress is not None:
            progress.running("writing_outputs", message="writing_outputs", indeterminate=True)
        transcript_path = default_transcript_path or self._resolve_output_path(base_name, output, stamp=publish_stamp)
        metadata_path = self._resolve_metadata_path(transcript_path)
        if not transcription.get("_reused"):
            transcript_path.parent.mkdir(parents=True, exist_ok=True)
            transcript_path.write_text(text + "\n", encoding="utf-8")

        metadata = transcription.get("_metadata") or {
            "source": {
                "raw_input": source.raw_input,
                "kind": source.kind,
                "bv": source.bv,
                "url": source.url,
                "path": str(source.path) if source.path else None,
            },
            "engine": self.transcriber.name,
            "model": transcription.get("model"),
            "audio_path": str(audio_path),
            "video_path": str(video_path) if video_path else None,
            "download": downloaded.metadata if downloaded else None,
            "monitor": dict(source_meta) if source_meta else None,
            # 发布时刻（监控传入 / 从【直播回放】标题截取），海报标题与产物命名都用它
            "publish_time": publish_stamp.isoformat() if publish_stamp else None,
            "language": transcription.get("language"),
            "generated_at": datetime.now().isoformat(),
        }
        if not transcription.get("_reused"):
            metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")

        result = TranscriptResult(
            source=source,
            engine=self.transcriber.name,
            model=str(transcription.get("model") or ""),
            text=text,
            audio_path=audio_path,
            transcript_path=transcript_path,
            metadata_path=metadata_path,
            video_path=video_path,
            metadata=metadata,
        )
        self._maybe_run_insight(result, progress=progress)
        return result

    def _rebuild_from_cached_transcript(
        self,
        source: Any,
        cached_transcript: Path,
        *,
        progress: ProgressReporter | None = None,
    ) -> TranscriptResult:
        """同 BV 的转写稿已存在：直接读本地文件重建结果，不再下载/转写。"""
        if progress is not None:
            progress.running("transcribing", message="transcript_cached", stage_progress=1.0)
        text = cached_transcript.read_text(encoding="utf-8").strip()
        metadata_path = self._resolve_metadata_path(cached_transcript)
        try:
            metadata: dict[str, Any] = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            metadata = {}
        if not metadata:
            metadata = {
                "source": {
                    "raw_input": source.raw_input,
                    "kind": source.kind,
                    "bv": source.bv,
                    "url": source.url,
                    "path": str(source.path) if source.path else None,
                },
                "engine": self.transcriber.name,
                "monitor": None,
                "publish_time": None,
                "generated_at": datetime.now().isoformat(),
            }
        audio_path = Path(metadata["audio_path"]) if metadata.get("audio_path") else (
            self.settings.audio_dir / f"{source.bv}.wav" if source.bv else cached_transcript.with_suffix(".wav")
        )
        result = TranscriptResult(
            source=source,
            engine=str(metadata.get("engine") or self.transcriber.name),
            model=str(metadata.get("model") or ""),
            text=text,
            audio_path=audio_path,
            transcript_path=cached_transcript,
            metadata_path=metadata_path,
            video_path=Path(metadata["video_path"]) if metadata.get("video_path") else None,
            metadata=metadata,
        )
        self._maybe_run_insight(result, progress=progress)
        return result

    def _transcribe_with_reuse(
        self,
        audio_path: Path,
        *,
        prompt: str | None,
        progress: ProgressReporter | None,
        base_name: str,
        output: Path | None,
        publish_stamp: datetime | None,
        default_path: Path | None,
    ) -> dict[str, Any]:
        """转写前先看是否已有同命名的转写稿；有则直接复用，不再调转写引擎。

        BV 级判重已在 transcribe() 入口短路处理，这里兜底非 BV 来源
        （本地音视频文件等）的同名复用。B2T_REUSE_CACHE=0 可强制全流程重跑。
        """
        if _reuse_enabled() and output is None and default_path is not None:
            transcript_path = default_path
            if transcript_path.is_file():
                cached_text = transcript_path.read_text(encoding="utf-8").strip()
                if cached_text:
                    metadata_path = self._resolve_metadata_path(transcript_path)
                    metadata: dict[str, Any] = {}
                    try:
                        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        metadata = {}
                    if progress is not None:
                        progress.running("transcribing", message="transcript_cached", stage_progress=1.0)
                    return {
                        "text": cached_text,
                        "model": metadata.get("model"),
                        "language": metadata.get("language"),
                        "_reused": True,
                        "_metadata": metadata,
                    }
        return self.transcriber.transcribe(audio_path, prompt=prompt, progress=progress)

    def _maybe_run_insight(
        self,
        result: TranscriptResult,
        progress: ProgressReporter | None = None,
    ) -> None:
        """转写成功后可选执行 AI 洞察；失败只记录，不影响转写结果。"""
        import os

        if os.getenv("B2T_INSIGHT", "1").strip().lower() in {"0", "false", "no", "off"}:
            return

        from b2t.insight import run_insight
        from b2t.user_config import AppConfig

        cfg = AppConfig.load(self.settings).insight
        if not cfg.enabled:
            return

        try:
            insight_result = run_insight(
                result.transcript_path,
                cfg=cfg,
                settings=self.settings,
                progress=progress,
            )
        except Exception as exc:  # noqa: BLE001 - 洞察失败不能拖垮转写主流程
            self._record_insight_outcome(result, {"insight_error": str(exc)})
            return
        self._record_insight_outcome(
            result,
            {
                "insight": {
                    "insight_path": str(insight_result.insight_path),
                    "poster_path": str(insight_result.poster_path),
                    "poster_mode": insight_result.poster_mode,
                    "pushed_dingtalk": insight_result.pushed_dingtalk,
                }
            },
        )

    def _record_insight_outcome(self, result: TranscriptResult, payload: dict[str, Any]) -> None:
        """把洞察结果写回 result.metadata 与落盘的 metadata 文件，供 CLI/Web 展示。"""
        result.metadata.update(payload)
        metadata_path = result.metadata_path
        try:
            on_disk = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            on_disk = {}
        on_disk.update(payload)
        try:
            metadata_path.write_text(json.dumps(on_disk, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _extract_audio(self, video_path: Path, stem: str, progress: ProgressReporter | None = None) -> Path:
        audio_path = self.settings.audio_dir / f"{stem}.wav"
        if _reuse_enabled() and audio_path.is_file() and audio_path.stat().st_size > 0:
            # 同名 wav 已存在：跳过 ffmpeg，直接复用
            if progress is not None:
                progress.running("extracting_audio", message="audio_cached", stage_progress=1.0)
            return audio_path

        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise RuntimeError(
                "ffmpeg is required to extract audio but was not found. "
                "Put ffmpeg.exe into <project>/bin/ or set B2T_FFMPEG to its path."
            )

        if progress is None:
            result = subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-i",
                    str(video_path),
                    "-vn",
                    "-acodec",
                    "pcm_s16le",
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    str(audio_path),
                ],
                capture_output=True,
                encoding="utf-8",
            )
            if result.returncode != 0:
                stderr = result.stderr.strip() or "unknown ffmpeg error"
                raise RuntimeError(f"ffmpeg failed to extract audio: {stderr}")
            return audio_path

        duration = _probe_media_duration_seconds(video_path)
        progress.running(
            "extracting_audio",
            message="extracting_audio",
            stage_progress=0.0 if duration else None,
            indeterminate=duration is None,
        )
        command = [
            ffmpeg,
            "-y",
            "-i",
            str(video_path),
            "-vn",
            "-acodec",
            "pcm_s16le",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-progress",
            "pipe:1",
            "-nostats",
            str(audio_path),
        ]
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )
        assert process.stdout is not None
        for line in process.stdout:
            parsed_seconds = _parse_ffmpeg_progress_seconds(line.strip())
            if parsed_seconds is None or duration in (None, 0):
                continue
            progress.running(
                "extracting_audio",
                message="extracting_audio",
                stage_progress=min(1.0, parsed_seconds / duration),
            )
        stderr_text = ""
        if process.stderr is not None:
            stderr_text = process.stderr.read()
        returncode = process.wait()
        if returncode != 0:
            stderr = stderr_text.strip() or "unknown ffmpeg error"
            raise RuntimeError(f"ffmpeg failed to extract audio: {stderr}")
        return audio_path

    def _resolve_output_path(
        self, base_name: str, output: Path | None, stamp: datetime | None = None, bv: str | None = None
    ) -> Path:
        if output is None:
            timestamp = (stamp or datetime.now()).strftime("%Y%m%d-%H%M%S")
            prefix = f"{bv}-{safe_stem(base_name)}" if bv else safe_stem(base_name)
            return self.settings.transcripts_original_dir / f"{prefix}-{timestamp}.txt"

        output = output.expanduser()
        if output.suffix.lower() != ".txt":
            if output.exists() and output.is_dir():
                return output / f"{safe_stem(base_name)}.txt"
            return output.with_suffix(".txt")
        return output

    def _resolve_metadata_path(self, transcript_path: Path) -> Path:
        if transcript_path.is_relative_to(self.settings.workspace_root):
            return self.settings.metadata_dir / f"{transcript_path.stem}.json"
        return transcript_path.with_suffix(".json")


def _parse_publish_time(value: str) -> datetime | None:
    """解析发布日期/标题里的发布时刻；支持 YYYY-MM-DD、ISO、「2026年10月27日22点场」。"""
    return parse_publish_datetime(value)


def _reuse_enabled() -> bool:
    """阶段性复用开关：B2T_REUSE_CACHE=0 强制全流程重跑。"""
    import os

    return os.getenv("B2T_REUSE_CACHE", "1").strip().lower() not in {"0", "false", "no", "off"}


def _lookup_cached_publish_time(bv: str, metadata_dir: Path) -> datetime | None:
    """在历史 metadata 里找同一 BV 上次解析出的发布时刻（找不到返回 None）。"""
    if not metadata_dir.is_dir():
        return None
    for path in sorted(metadata_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        src = data.get("source") or {}
        if src.get("bv") == bv and data.get("publish_time"):
            try:
                return datetime.fromisoformat(str(data["publish_time"]))
            except ValueError:
                return None
    return None


def _find_cached_transcript(bv: str, transcripts_dir: Path) -> Path | None:
    """按 BV 号前缀查找已有转写稿（BV-标题-时间戳.txt），命中非空即复用。"""
    if not transcripts_dir.is_dir():
        return None
    candidates = [
        p for p in transcripts_dir.glob(f"{bv}-*.txt")
        if p.is_file() and p.read_text(encoding="utf-8").strip()
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def _parse_ffmpeg_progress_seconds(line: str) -> float | None:
    if line.startswith("out_time_ms="):
        try:
            return int(line.split("=", 1)[1]) / 1_000_000
        except ValueError:
            return None
    if line.startswith("out_time_us="):
        try:
            return int(line.split("=", 1)[1]) / 1_000_000
        except ValueError:
            return None
    return None


def _probe_media_duration_seconds(video_path: Path) -> float | None:
    ffprobe = find_ffprobe()
    if not ffprobe:
        return None
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        capture_output=True,
        encoding="utf-8",
    )
    if result.returncode != 0:
        return None
    try:
        value = float((result.stdout or "").strip())
    except ValueError:
        return None
    return value if value > 0 else None
