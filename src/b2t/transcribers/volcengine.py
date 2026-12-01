from __future__ import annotations

import base64
import io
import json
import subprocess
import time
import uuid
import wave
from pathlib import Path
from typing import Any

from b2t.binaries import find_ffmpeg
from b2t.i18n import dependency_sync_guidance
from b2t.transcribers.base import Transcriber

# 极速版（1.0）：同步返回，支持 base64 音频，资源 ID volc.bigasr.auc_turbo
FLASH_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/recognize/flash"
# 标准版（2.0）：submit + query 异步，资源 ID volc.seedasr.auc
STANDARD_SUBMIT_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/submit"
STANDARD_QUERY_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/query"

# 极速版限制：音频 ≤ 100MB、时长 ≤ 2h；官方建议控制在 20MB 内更稳
FLASH_MAX_BYTES = 100 * 1024 * 1024
FLASH_SOFT_LIMIT_BYTES = 18 * 1024 * 1024
# 标准版限制：音频 ≤ 512MB、时长 ≤ 5h
STANDARD_MAX_BYTES = 500 * 1024 * 1024
STANDARD_SOFT_LIMIT_BYTES = 100 * 1024 * 1024

CLOUD_AUDIO_FORMATS = {"wav", "mp3", "ogg", "opus"}
PENDING_CODES = {"20000001", "20000002"}
SILENT_CODE = "20000003"

# 常见错误码 → 可操作的中文提示
ERROR_HINTS: dict[str, str] = {
    "45000010": (
        "API Key 无效：确认用的是豆包语音控制台的 API Key（新版），"
        "而不是火山方舟或访问控制 AK/SK。"
    ),
    "45000030": (
        "该 Key 未开通所选资源。极速版是 volc.bigasr.auc_turbo，"
        "标准版 2.0 是 volc.seedasr.auc（控制台「录音文件识别2.0」）；"
        "资源 ID 在控制台界面上看不到，运行 `bili-live-ai-summary probe` 可直接查出这个 Key 已开通哪一个。"
        "另需确认开通服务与 API Key 属于同一个项目。"
    ),
    "45000001": "请求参数有误：检查 audio.format 与 model_name 是否与文档一致。",
    "45000002": "音频为空或格式无法解析：确认本地音频文件完整。",
    "45000151": "音频解码失败：尝试换 mp3/wav（16k 单声道）后重试。",
}

# 控制台界面上不显示资源 ID，只显示产品名，因此列出来供 probe 自查
KNOWN_RESOURCES: tuple[tuple[str, str], ...] = (
    ("volc.seedasr.auc", "录音文件识别 2.0（Doubao-Seed-ASR）"),
    ("volc.bigasr.auc_turbo", "大模型录音文件识别 · 极速版"),
    ("volc.bigasr.auc", "录音文件识别 1.0"),
    ("volc.bigasr.sauc.duration", "流式语音识别大模型（小时版）"),
)


def probe_resources(
    *,
    api_key: str = "",
    app_key: str = "",
    access_key: str = "",
    timeout: int = 60,
) -> list[dict[str, Any]]:
    """用 1 秒静音音频探测 API Key 对各已知语音资源的授权情况。

    控制台只显示产品名、不显示资源 ID，遇到 45000030 时靠这个函数反查最快。
    静音音频会被识别为「无语音」，只消耗极少量额度。
    """
    try:
        import requests
    except ImportError as exc:
        raise RuntimeError(
            f"Volcengine support is not installed. {dependency_sync_guidance('en-US')}"
        ) from exc

    probe = VolcengineFlashTranscriber(
        api_key=api_key,
        app_key=app_key,
        access_key=access_key,
    )
    auth_headers = probe._build_headers()
    if not auth_headers:
        raise RuntimeError("Volcengine provider requires API credentials. Run `bili-live-ai-summary bootstrap` first.")

    audio_data = base64.b64encode(_silence_wav()).decode("utf-8")
    results: list[dict[str, Any]] = []

    for resource_id, label in KNOWN_RESOURCES:
        headers = {
            **auth_headers,
            "X-Api-Resource-Id": resource_id,
            "X-Api-Request-Id": str(uuid.uuid4()),
            "X-Api-Sequence": "-1",
        }
        payload = {
            "user": {"uid": probe._user_uid()},
            "audio": {"format": "wav", "data": audio_data},
            "request": {"model_name": probe.model_name, "show_utterances": True},
        }
        url = FLASH_URL if "turbo" in resource_id else STANDARD_SUBMIT_URL

        try:
            response = requests.post(url, headers=headers, json=payload, timeout=timeout)
        except Exception as exc:  # 网络异常也要给出可读结果，而不是整体中断
            results.append(
                {
                    "resource_id": resource_id,
                    "label": label,
                    "status": "error",
                    "code": "",
                    "message": str(exc)[:200],
                }
            )
            continue

        code, message = _extract_error((getattr(response, "text", "") or "").strip(), response.headers)
        if code in {"20000000", SILENT_CODE} or code in PENDING_CODES:
            status = "granted"
        elif code == "45000030":
            status = "denied"
        else:
            status = "error"
        results.append(
            {
                "resource_id": resource_id,
                "label": label,
                "status": status,
                "code": code,
                "message": message[:200],
            }
        )

    return results


def _silence_wav(seconds: float = 1.0, sample_rate: int = 16000) -> bytes:
    """生成一段单声道 16bit 静音 wav，用于权限探测。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(b"\x00\x00" * int(seconds * sample_rate))
    return buffer.getvalue()


class VolcengineFlashTranscriber(Transcriber):
    """火山引擎录音文件识别。

    按 ``resource_id`` 自动选择协议：
    - 含 ``turbo``（volc.bigasr.auc_turbo）→ 极速版，一次请求同步返回；
    - 其它（如 volc.seedasr.auc）→ 标准版 2.0，submit 后轮询 query。
    """

    name = "volcengine"

    def __init__(
        self,
        *,
        api_key: str = "",
        app_key: str = "",
        access_key: str = "",
        resource_id: str = "volc.bigasr.auc_turbo",
        model_name: str = "bigmodel",
        use_itn: bool = True,
        poll_interval: float = 3.0,
        poll_timeout: float = 1800.0,
    ) -> None:
        self.api_key = api_key.strip()
        self.app_key = app_key.strip()
        self.access_key = access_key.strip()
        self.resource_id = resource_id
        self.model_name = model_name
        self.use_itn = use_itn
        self.poll_interval = poll_interval
        self.poll_timeout = poll_timeout

    def transcribe(
        self,
        audio_path: Path,
        *,
        prompt: str | None = None,
        progress=None,
    ) -> dict[str, Any]:
        if progress is not None:
            progress.running("transcribing", message="transcribing", indeterminate=True)
        try:
            import requests
        except ImportError as exc:
            raise RuntimeError(
                "Volcengine support is not installed. "
                f"{dependency_sync_guidance('en-US')}"
            ) from exc

        auth_headers = self._build_headers()
        if not auth_headers:
            raise RuntimeError("Volcengine provider requires API credentials. Run `bili-live-ai-summary bootstrap` first.")

        headers = {
            **auth_headers,
            "X-Api-Resource-Id": self.resource_id,
            "X-Api-Request-Id": str(uuid.uuid4()),
            "X-Api-Sequence": "-1",
        }

        if self._uses_flash():
            return self._transcribe_flash(requests, headers, audio_path, prompt=prompt, progress=progress)
        return self._transcribe_standard(requests, headers, audio_path, prompt=prompt, progress=progress)

    # ── 极速版：一次请求同步返回 ─────────────────────────────

    def _transcribe_flash(
        self,
        requests: Any,
        headers: dict[str, str],
        audio_path: Path,
        *,
        prompt: str | None,
        progress: Any,
    ) -> dict[str, Any]:
        upload_path, is_temporary = self._prepare_audio(
            audio_path,
            progress=progress,
            soft_limit=FLASH_SOFT_LIMIT_BYTES,
            max_bytes=FLASH_MAX_BYTES,
        )
        try:
            payload = self._build_payload(upload_path, prompt=prompt)
            response = requests.post(FLASH_URL, headers=headers, json=payload, timeout=600)
        finally:
            if is_temporary:
                upload_path.unlink(missing_ok=True)

        self._raise_for_error(response)
        status_code = response.headers.get("X-Api-Status-Code", "")
        if status_code == SILENT_CODE:
            return self._empty_result()
        return self._parse_result(response.json())

    # ── 标准版 2.0：submit + 轮询 query ──────────────────────

    def _transcribe_standard(
        self,
        requests: Any,
        headers: dict[str, str],
        audio_path: Path,
        *,
        prompt: str | None,
        progress: Any,
    ) -> dict[str, Any]:
        upload_path, is_temporary = self._prepare_audio(
            audio_path,
            progress=progress,
            soft_limit=STANDARD_SOFT_LIMIT_BYTES,
            max_bytes=STANDARD_MAX_BYTES,
        )
        try:
            payload = self._build_payload(upload_path, prompt=prompt)
            submitted = requests.post(STANDARD_SUBMIT_URL, headers=headers, json=payload, timeout=600)
        finally:
            if is_temporary:
                upload_path.unlink(missing_ok=True)

        self._raise_for_error(submitted)
        if submitted.headers.get("X-Api-Status-Code", "") == SILENT_CODE:
            return self._empty_result()

        deadline = time.monotonic() + self.poll_timeout
        while True:
            time.sleep(self.poll_interval)
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"Volcengine standard API timed out after {self.poll_timeout:.0f}s. "
                    "The task may still be running; retry later or raise poll_timeout."
                )
            queried = requests.post(STANDARD_QUERY_URL, headers=headers, json={}, timeout=120)
            self._raise_for_error(queried)
            status_code = queried.headers.get("X-Api-Status-Code", "")
            if status_code in PENDING_CODES:
                if progress is not None:
                    progress.running("transcribing", message="transcribing", indeterminate=True)
                continue
            if status_code == SILENT_CODE:
                return self._empty_result()
            return self._parse_result(queried.json())

    # ── 公共逻辑 ────────────────────────────────────────────

    def _uses_flash(self) -> bool:
        return "turbo" in self.resource_id.lower()

    def _build_payload(self, upload_path: Path, *, prompt: str | None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "user": {"uid": self._user_uid()},
            "audio": {
                "format": upload_path.suffix.lstrip(".").lower() or "wav",
                "data": base64.b64encode(upload_path.read_bytes()).decode("utf-8"),
            },
            "request": {
                "model_name": self.model_name,
                "show_utterances": True,
                "enable_itn": self.use_itn,
            },
        }
        if prompt:
            payload["request"]["context"] = prompt
        return payload

    def _raise_for_error(self, response: Any) -> None:
        if response.status_code != 200:
            body = (getattr(response, "text", "") or "").strip()
            code, message = _extract_error(body, response.headers)
            raise RuntimeError(_format_error(response.status_code, code, message))
        status_code = response.headers.get("X-Api-Status-Code", "")
        if status_code not in {"20000000", SILENT_CODE} and status_code not in PENDING_CODES:
            raise RuntimeError(
                _format_error(200, status_code, response.headers.get("X-Api-Message", ""))
            )

    def _parse_result(self, data: dict[str, Any]) -> dict[str, Any]:
        result = data.get("result", {}) or {}
        utterances = result.get("utterances") or []
        text = "\n".join(item.get("text", "") for item in utterances if item.get("text")).strip()
        if not text:
            text = (result.get("text") or "").strip()
        return {
            "text": text,
            "segments": utterances,
            "language": None,
            "model": self.model_name,
            "raw_response": data,
        }

    def _empty_result(self) -> dict[str, Any]:
        return {
            "text": "",
            "segments": [],
            "language": None,
            "model": self.model_name,
            "raw_response": {},
        }

    def _prepare_audio(
        self,
        audio_path: Path,
        *,
        progress=None,
        soft_limit: int = FLASH_SOFT_LIMIT_BYTES,
        max_bytes: int = FLASH_MAX_BYTES,
    ) -> tuple[Path, bool]:
        """云端上传前预处理：格式不支持或体积过大时转码为 16k 单声道 mp3。

        返回 (上传路径, 是否为临时文件)；临时文件由调用方在请求结束后删除。
        """
        audio_path = Path(audio_path)
        suffix = audio_path.suffix.lstrip(".").lower()
        size = audio_path.stat().st_size
        if suffix in CLOUD_AUDIO_FORMATS and size <= soft_limit:
            return audio_path, False

        if progress is not None:
            progress.running("transcribing", message="compressing_audio", indeterminate=True)
        compressed = self._compress(audio_path)
        if compressed.stat().st_size > max_bytes:
            compressed.unlink(missing_ok=True)
            raise RuntimeError(
                "Audio exceeds the size limit of the Volcengine recording recognition API "
                "even after compression. Split it into chunks before transcribing."
            )
        return compressed, True

    def _compress(self, audio_path: Path) -> Path:
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise RuntimeError(
                "ffmpeg is required to compress audio for the Volcengine API. "
                "Put ffmpeg.exe into <project>/bin/ or set B2T_FFMPEG to its path."
            )
        target = audio_path.with_name(f"{audio_path.stem}.upload.mp3")
        command = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(audio_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-b:a",
            "48k",
            "-f",
            "mp3",
            str(target),
        ]
        completed = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
        if completed.returncode != 0 or not target.exists():
            target.unlink(missing_ok=True)
            stderr = (completed.stderr or "").strip() or "unknown ffmpeg error"
            raise RuntimeError(f"ffmpeg failed to compress audio: {stderr}")
        return target

    def _build_headers(self) -> dict[str, str]:
        if self.api_key:
            return {"X-Api-Key": self.api_key, "Content-Type": "application/json"}
        if self.app_key and self.access_key:
            return {
                "X-Api-App-Key": self.app_key,
                "X-Api-Access-Key": self.access_key,
                "Content-Type": "application/json",
            }
        return {}

    def _user_uid(self) -> str:
        return self.api_key or self.app_key


def _extract_error(body: str, headers: Any) -> tuple[str, str]:
    """从响应体 JSON 或响应头里取出错误码与错误信息。"""
    payload: Any = None
    if body:
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
    if isinstance(payload, dict):
        header = payload.get("header")
        if isinstance(header, dict) and header.get("code") is not None:
            return str(header.get("code", "")), str(header.get("message", ""))
    code = str(headers.get("X-Api-Status-Code", "") or "")
    message = str(headers.get("X-Api-Message", "") or "")
    if not message and body:
        message = body[:300]
    return code, message


def _format_error(http_status: int, code: str, message: str) -> str:
    head = f"Volcengine recognize failed: HTTP {http_status} [{code or 'unknown'}] {message}".strip()
    hint = ERROR_HINTS.get(code, "")
    return f"{head}\n提示：{hint}" if hint else head
