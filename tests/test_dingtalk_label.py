"""钉钉消息标题（label）格式：AI概要.视频(B站)-UP名称-视频title。"""

import json
from pathlib import Path

from b2t.config import Settings
from b2t.insight import DINGTALK_LABEL_MAX, build_dingtalk_label, run_insight
from b2t.user_config import AppConfig


def test_label_contains_prefix_uploader_and_title() -> None:
    label = build_dingtalk_label(
        "【直播回放】聊聊天 2026年10月27日22点场", "笨笨的韭菜"
    )
    assert label == "AI概要.视频(B站)-笨笨的韭菜-【直播回放】聊聊天 2026年10月27日22点场"


def test_label_without_uploader_keeps_title_only() -> None:
    assert build_dingtalk_label("某个视频") == "AI概要.视频(B站)-某个视频"


def test_label_without_any_extra_info_is_prefix_only() -> None:
    assert build_dingtalk_label("", "") == "AI概要.视频(B站)"


def test_label_is_truncated_to_avoid_dingtalk_folding() -> None:
    label = build_dingtalk_label("标" * 200, "UP主")

    assert len(label) == DINGTALK_LABEL_MAX
    assert label.endswith("…")


def test_run_insight_pushes_label_with_uploader_and_title(tmp_path: Path, monkeypatch) -> None:
    """端到端：推送用的 title 必须是拼接后的 label，而不是裸视频标题。"""
    settings = Settings.from_workspace(tmp_path / ".b2t")
    settings.ensure_directories()
    transcript = settings.transcripts_original_dir / "直播回放-聊聊天-20261027-220000.txt"
    transcript.write_text("测试转写稿", encoding="utf-8")

    (settings.metadata_dir / f"{transcript.stem}.json").write_text(
        json.dumps(
            {
                "monitor": {
                    "title": "【直播回放】聊聊天 2026年10月27日22点场",
                    "uploader": "笨笨的韭菜",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    cfg = AppConfig.load(settings).insight
    cfg.llm_base_url = "https://llm.example.com/v1/chat/completions"
    cfg.llm_api_key = "k"
    cfg.llm_model = "m"
    cfg.image_public_url = ""

    captured: list[dict] = []
    monkeypatch.setattr("b2t.insight.is_configured", lambda *a, **k: True)
    monkeypatch.setattr(
        "b2t.insight.push_notification", lambda msg, **k: captured.append(msg)
    )
    monkeypatch.setattr(
        "b2t.insight.chat_report", lambda prompt, *, effective: ("### 摘要\n内容", "m")
    )

    result = run_insight(transcript, cfg=cfg, settings=settings)

    assert result.pushed_dingtalk is True
    assert len(captured) == 1
    # 标题（label）由 push_dingding_sign_by_up 渲染成正文首行 `##### **label**`
    assert captured[0]["label"] == (
        "AI概要.视频(B站)-笨笨的韭菜-【直播回放】聊聊天 2026年10月27日22点场"
    )
    assert captured[0]["content"] == "### 摘要\n内容"  # 没配公网图片 → 报告进 content
    assert captured[0]["img"] == ""


def test_brand_from_config_drives_label_prefix() -> None:
    """config.json → insight.brand 决定标题前缀，不再写死在代码里。"""
    label = build_dingtalk_label("某视频", "某UP", "AI周报(B站)")

    assert label == "AI周报(B站)-某UP-某视频"


def test_brand_env_overrides_config(tmp_path: Path, monkeypatch) -> None:
    from b2t.insight import resolve_effective_config

    cfg = AppConfig.load(Settings.from_workspace(tmp_path / ".b2t")).insight
    cfg.llm_base_url = "https://llm.example.com/v1/chat/completions"
    cfg.llm_api_key = "k"
    cfg.llm_model = "m"
    cfg.brand = "配置里的品牌"

    assert resolve_effective_config(cfg)["brand"] == "配置里的品牌"

    monkeypatch.setenv("B2T_BRAND", "环境变量品牌")
    assert resolve_effective_config(cfg)["brand"] == "环境变量品牌"


def test_empty_brand_falls_back_to_default() -> None:
    assert build_dingtalk_label("某视频", "", "").startswith("AI概要.视频(B站)")
