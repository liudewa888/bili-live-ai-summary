from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from b2t.transcribers.volcengine import FLASH_URL, VolcengineFlashTranscriber, probe_resources


class FakeResponse:
    status_code = 200
    headers = {
        "X-Api-Status-Code": "20000000",
        "X-Api-Message": "OK",
    }

    def json(self) -> dict[str, Any]:
        return {
            "result": {
                "text": "hello",
                "utterances": [{"text": "hello"}],
            }
        }


def test_volcengine_flash_uses_api_key_as_user_uid(tmp_path, monkeypatch) -> None:
    audio_path = tmp_path / "sample.wav"
    audio_path.write_bytes(b"audio")
    calls: list[dict[str, Any]] = []

    def post(
        url: str,
        *,
        headers: dict[str, str],
        json: dict[str, Any],
        timeout: int,
    ) -> FakeResponse:
        calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        return FakeResponse()

    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(post=post))

    result = VolcengineFlashTranscriber(api_key=" app-key ").transcribe(audio_path)

    assert result["text"] == "hello"
    assert calls[0]["url"] == FLASH_URL
    assert calls[0]["headers"]["X-Api-Key"] == "app-key"
    assert calls[0]["json"]["user"]["uid"] == "app-key"


def test_volcengine_flash_uses_legacy_app_key_as_user_uid(tmp_path, monkeypatch) -> None:
    audio_path = tmp_path / "sample.wav"
    audio_path.write_bytes(b"audio")
    calls: list[dict[str, Any]] = []

    def post(
        url: str,
        *,
        headers: dict[str, str],
        json: dict[str, Any],
        timeout: int,
    ) -> FakeResponse:
        calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        return FakeResponse()

    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(post=post))

    transcriber = VolcengineFlashTranscriber(app_key=" legacy-app ", access_key=" access-token ")
    result = transcriber.transcribe(audio_path)

    assert result["text"] == "hello"
    assert calls[0]["headers"]["X-Api-App-Key"] == "legacy-app"
    assert calls[0]["headers"]["X-Api-Access-Key"] == "access-token"
    assert calls[0]["json"]["user"]["uid"] == "legacy-app"


class FailingResponse:
    def __init__(self, status_code: int, body: str, headers: dict[str, str]) -> None:
        self.status_code = status_code
        self.text = body
        self.headers = headers


def test_volcengine_reports_unopened_resource_with_actionable_hint(tmp_path, monkeypatch) -> None:
    audio_path = tmp_path / "sample.wav"
    audio_path.write_bytes(b"audio")
    body = json.dumps(
        {
            "header": {
                "code": 45000030,
                "message": "[resource_id=volc.bigasr.auc_turbo] requested resource not granted",
            }
        }
    )

    def post(url: str, *, headers: dict[str, str], json: Any, timeout: int) -> FailingResponse:
        return FailingResponse(403, body, {})

    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(post=post))

    with pytest.raises(RuntimeError) as excinfo:
        VolcengineFlashTranscriber(api_key="dummy-key").transcribe(audio_path)

    message = str(excinfo.value)
    assert "45000030" in message
    assert "auc_turbo" in message
    assert "开通" in message


def test_volcengine_reports_invalid_key_hint(tmp_path, monkeypatch) -> None:
    audio_path = tmp_path / "sample.wav"
    audio_path.write_bytes(b"audio")

    def post(url: str, *, headers: dict[str, str], json: Any, timeout: int) -> FailingResponse:
        return FailingResponse(
            401,
            json_module.dumps({"header": {"code": 45000010, "message": "Invalid X-Api-Key"}}),
            {},
        )

    json_module = json
    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(post=post))

    with pytest.raises(RuntimeError) as excinfo:
        VolcengineFlashTranscriber(api_key="dummy-key").transcribe(audio_path)

    assert "45000010" in str(excinfo.value)
    assert "API Key" in str(excinfo.value)


class QueueResponse:
    def __init__(self, status_code: int, code: str, payload: dict[str, Any] | None = None) -> None:
        self.status_code = status_code
        self.headers = {"X-Api-Status-Code": code, "X-Api-Message": "OK"}
        self._payload = payload
        self.text = json.dumps(payload) if payload else ""

    def json(self) -> dict[str, Any]:
        return self._payload or {}


def test_volcengine_standard_mode_submits_then_polls(tmp_path, monkeypatch) -> None:
    audio_path = tmp_path / "sample.wav"
    audio_path.write_bytes(b"audio")

    urls: list[str] = []

    def post(url: str, *, headers: dict[str, str], json: Any, timeout: int) -> QueueResponse:
        urls.append(url)
        if url.endswith("/submit"):
            return QueueResponse(200, "20000000")
        query_count = len([u for u in urls if u.endswith("/query")])
        if query_count == 1:
            return QueueResponse(200, "20000001")
        return QueueResponse(
            200, "20000000", {"result": {"utterances": [{"text": "你好"}, {"text": "世界"}]}}
        )

    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(post=post))
    monkeypatch.setattr("b2t.transcribers.volcengine.time.sleep", lambda _seconds: None)

    transcriber = VolcengineFlashTranscriber(api_key="key", resource_id="volc.seedasr.auc")
    result = transcriber.transcribe(audio_path)

    assert result["text"] == "你好\n世界"
    assert len(result["segments"]) == 2
    assert urls[0].endswith("/submit")
    assert [u for u in urls if u.endswith("/query")] != []


def test_probe_resources_separates_granted_from_denied(monkeypatch) -> None:
    seen: dict[str, str] = {}

    def post(url: str, *, headers: dict[str, str], json: Any, timeout: int) -> QueueResponse:
        resource = headers["X-Api-Resource-Id"]
        seen[resource] = url
        if resource == "volc.seedasr.auc":
            return QueueResponse(200, "20000000")
        body = {"header": {"code": 45000030, "message": "requested resource not granted"}}
        return QueueResponse(403, "45000030", body)

    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(post=post))

    rows = probe_resources(api_key="key")
    by_id = {row["resource_id"]: row for row in rows}

    assert by_id["volc.seedasr.auc"]["status"] == "granted"
    assert by_id["volc.bigasr.auc_turbo"]["status"] == "denied"
    # 极速版走 flash，标准版走 submit
    assert seen["volc.bigasr.auc_turbo"].endswith("/flash")
    assert seen["volc.seedasr.auc"].endswith("/submit")
