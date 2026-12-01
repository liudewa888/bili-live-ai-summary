from __future__ import annotations

import os
from pathlib import Path

from b2t.config import Settings
from b2t.downloaders import YtDlpDownloader
from b2t.pipeline import B2TPipeline
from b2t.transcribers import LocalWhisperTranscriber
from b2t.user_config import AppConfig


def build_pipeline(
    *,
    settings: Settings,
    config: AppConfig,
    provider: str | None = None,
    model: str | None = None,
) -> B2TPipeline:
    selected_provider = (provider or config.default_provider).strip().lower()
    selected_model = (model or config.default_model).strip()

    if selected_provider == "whisper":
        transcriber = LocalWhisperTranscriber(model=selected_model or "small")
    elif selected_provider == "sensevoice":
        from b2t.transcribers.sensevoice_local import SenseVoiceSmallTranscriber

        model_dir_text = selected_model or config.sensevoice.model_dir
        if not model_dir_text:
            raise RuntimeError("SenseVoice provider requires a local model directory. Run `bili-live-ai-summary bootstrap` first.")
        transcriber = SenseVoiceSmallTranscriber(
            model_dir=Path(model_dir_text).expanduser(),
            language=config.sensevoice.language,
            use_itn=config.sensevoice.use_itn,
        )
    elif selected_provider == "volcengine":
        from b2t.transcribers.volcengine import VolcengineFlashTranscriber

        transcriber = VolcengineFlashTranscriber(
            # 优先使用环境变量，避免把密钥明文写进 config.json
            api_key=os.getenv("B2T_VOLC_API_KEY") or config.volcengine.api_key,
            app_key=os.getenv("B2T_VOLC_APP_KEY") or config.volcengine.app_key,
            access_key=os.getenv("B2T_VOLC_ACCESS_KEY") or config.volcengine.access_key,
            resource_id=config.volcengine.resource_id,
            model_name=selected_model or config.volcengine.model_name,
            use_itn=config.volcengine.use_itn,
        )
    else:
        raise RuntimeError(f"Unsupported provider: {selected_provider}")

    return B2TPipeline(
        settings=settings,
        downloader=YtDlpDownloader(audio_only=_env_audio_only()),
        transcriber=transcriber,
    )


def _env_audio_only() -> bool:
    """B2T_AUDIO_ONLY=0/false/no/off 时改为下载完整视频，默认只下音频。"""
    return os.getenv("B2T_AUDIO_ONLY", "1").strip().lower() not in {"0", "false", "no", "off"}
