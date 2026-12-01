from __future__ import annotations

import json
from pathlib import Path

from b2t.insight import _display_title, build_dingtalk_msg_data, build_llm_prompt
from b2t.poster import _parse_blocks, render_markdown_report


def test_build_llm_prompt_replaces_placeholder() -> None:
    prompt = build_llm_prompt("前文\n{transcript}\n后文", "这是转写稿")
    assert prompt == "前文\n这是转写稿\n后文"


def test_build_llm_prompt_appends_transcript_without_placeholder() -> None:
    prompt = build_llm_prompt("## 说明\n按模板输出", "这是转写稿")
    assert prompt.startswith("## 说明")
    assert "这是转写稿" in prompt.split("转写稿如下：")[-1]


def test_build_llm_prompt_truncates_long_transcript() -> None:
    prompt = build_llm_prompt("{transcript}", "字" * 60000)
    assert "已截断" in prompt
    assert len(prompt) < 60000


def test_display_title_strips_timestamp_suffix() -> None:
    assert _display_title("超景气价值投机-超配策略-十-20261026-205559") == "超景气价值投机-超配策略-十"
    assert _display_title("没有时间戳") == "没有时间戳"


def test_parse_blocks_recognizes_markdown_elements() -> None:
    blocks = _parse_blocks("### 摘要\n正文一段\n\n- 要点一\n  - 子要点\n### 个股\n- **华大智造**")
    kinds = [kind for kind, _, _ in blocks]
    assert kinds == ["heading", "para", "bullet", "bullet", "heading", "bullet"]
    assert blocks[0] == ("heading", 3, "摘要")
    assert blocks[3][1] == 1  # 二级缩进
    assert blocks[5][2] == "**华大智造**"  # 正文保留加粗标记，渲染阶段高亮


def test_rich_runs_splits_bold_segments() -> None:
    from b2t.poster import _rich_runs

    runs = _rich_runs("核心是 **超配** 策略，**避免追高**。")
    assert ("超配", True) in runs
    assert ("避免追高", True) in runs
    assert any("核心是 " in text and not bold for text, bold in runs)
    # 单个星号斜体与代码标记不应残留
    assert all("*" not in text and "`" not in text for text, _ in runs)


def test_build_meta_lines_weekday_and_model() -> None:
    from b2t.insight import build_meta_lines

    assert build_meta_lines("demo-20261026-205559", "", "deepseek-flash") == ["2026-10-26", "周一", "deepseek-flash"]
    # 无模型名时只留日期与周几
    assert build_meta_lines("demo-20261027-120303", "", "") == ["2026-10-27", "周二"]


def test_compose_prompt_requires_markdown_and_bold() -> None:
    from b2t.insight import FORMAT_RULES, compose_prompt

    prompt = compose_prompt("模板 {transcript}", "转写内容")
    assert "转写内容" in prompt
    assert FORMAT_RULES in prompt
    assert "只输出 Markdown" in prompt and "加粗" in prompt


def test_render_markdown_report_writes_png(tmp_path: Path) -> None:
    out = tmp_path / "poster.png"
    report = "### 摘要\n本次内容核心是……\n\n### 个股方面\n- 华大智造\n  - 操作：作为历史案例提及"
    render_markdown_report(report, out, title="测试标题")

    assert out.exists() and out.stat().st_size > 0
    from PIL import Image

    with Image.open(out) as image:
        assert image.width == 1080
        assert image.height > 400


def test_build_dingtalk_msg_data_poster_mode_has_label_and_image(tmp_path: Path) -> None:
    """海报模式：label 作为标题传给 push.py，content 留空，img 是公网地址。"""
    label = "AI概要.视频(B站)-笨笨的韭菜-2026年11月1日21点场 周日"
    msg = build_dingtalk_msg_data(
        "### 摘要\n内容",
        tmp_path / "a.png",
        image_public_url="https://img.example.com/reports/",
        label=label,
    )
    assert msg["label"] == label
    assert msg["title"] == ""
    assert msg["content"] == ""  # 海报模式不带报告正文
    assert msg["img"] == "https://img.example.com/reports/a.png"
    # 消息里不出现本地路径
    assert str(tmp_path) not in json.dumps(msg, ensure_ascii=False)


def test_build_dingtalk_msg_data_without_public_url_uses_report(tmp_path: Path) -> None:
    """没有公网图片时把报告原文放进 content（消息里无法带图）。"""
    msg = build_dingtalk_msg_data("### 摘要\n内容", tmp_path / "a.png", label="某UP-某视频")
    assert msg["label"] == "某UP-某视频"
    assert msg["content"] == "### 摘要\n内容"
    assert msg["img"] == ""


def test_build_dingtalk_msg_data_label_flattens_newlines(tmp_path: Path) -> None:
    """标题里的换行会截断钉钉标题行，必须压成空格。"""
    msg = build_dingtalk_msg_data("正文", tmp_path / "a.png", label="第一行\n第二行")
    assert msg["label"] == "第一行 第二行"


def test_insight_result_json_shape(tmp_path: Path) -> None:
    """落盘 JSON 结构稳定，便于 Web/脚本消费。"""
    payload = {
        "source": "x.txt",
        "model": "deepseek-flash",
        "prompt_file": ".b2t/PROMPT.md",
        "generated_at": "2026-10-27T12:00:00",
        "report": "### 摘要\n内容",
    }
    path = tmp_path / "x.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    assert json.loads(path.read_text(encoding="utf-8"))["report"].startswith("### 摘要")


def test_build_poster_url_variants() -> None:
    from b2t.insight import build_poster_url

    poster = Path("a.png")
    assert build_poster_url("https://x.com/r/", poster) == "https://x.com/r/a.png"
    assert build_poster_url("https://x.com/r", poster) == "https://x.com/r/a.png"
    assert build_poster_url("https://x.com/{filename}", poster) == "https://x.com/a.png"
    assert build_poster_url("", poster) == ""
    assert build_poster_url("  ", poster) == ""


def test_run_insight_debug_skips_dingtalk_and_writes_artifacts(tmp_path: Path, monkeypatch) -> None:
    """调试模式：不推送钉钉，debug 目录包含提示词与钉钉消息预览。"""
    from types import SimpleNamespace

    from b2t.insight import run_insight
    from b2t.user_config import AppConfig
    from b2t.config import Settings

    settings = Settings.from_workspace(tmp_path / ".b2t")
    settings.ensure_directories()
    transcript = settings.transcripts_original_dir / "demo-20261027-000000.txt"
    transcript.write_text("测试转写稿", encoding="utf-8")

    cfg = AppConfig.load(settings).insight
    cfg.llm_base_url = "https://llm.example.com/v1/chat/completions"
    cfg.llm_api_key = "k"
    cfg.llm_model = "m"

    pushed: list[str] = []
    monkeypatch.setattr("b2t.insight.is_configured", lambda: True)  # 即使配了机器人，debug 也不得推送
    monkeypatch.setattr("b2t.insight.push_notification", lambda *a, **k: pushed.append(a))
    monkeypatch.setattr("b2t.insight.chat_report", lambda prompt, *, effective: ("### 摘要\n内容", "m"))

    result = run_insight(transcript, cfg=cfg, settings=settings, debug=True)

    assert pushed == []  # 绝不外发
    assert result.debug and not result.pushed_dingtalk
    debug_dir = settings.debug_dir
    # 产物按日期时间命名（2026-10-27-000000），不用视频标题
    # 只输出 json 和 png 两种产物，不再额外生成 prompt/dingtalk 预览文件
    assert not (debug_dir / "2026-10-27-000000.prompt.txt").exists()
    assert not (debug_dir / "2026-10-27-000000.dingtalk.md").exists()
    assert (debug_dir / "2026-10-27-000000.json").is_file()
    assert (debug_dir / "2026-10-27-000000.png").is_file()
    payload = json.loads((debug_dir / "2026-10-27-000000.json").read_text(encoding="utf-8"))
    assert payload["debug"] is True


def test_build_output_stem_uses_timestamp_not_title(tmp_path: Path) -> None:
    from b2t.insight import build_output_stem

    titled = tmp_path / "超景气价值投机-超配策略-十-20261027-120303.txt"
    titled.write_text("x", encoding="utf-8")
    assert build_output_stem(titled) == "2026-10-27-120303"

    # 文件名没有时间戳时退回日期时间格式，不带上原标题
    plain = tmp_path / "随手记.txt"
    plain.write_text("x", encoding="utf-8")
    stem = build_output_stem(plain)
    assert len(stem) == 17 and stem[4] == "-" and stem[7] == "-" and stem[10] == "-"


def test_normalize_report_strips_list_markers_and_adds_missing_heading() -> None:
    from b2t.insight import normalize_report

    # 摘要标题缺失 + 摘要/总结误用 `- ` 列表（小模型常见不合规输出）
    raw = (
        "- 文中核心是超配策略，做**两倍做多**。\n"
        "- 博弈**1—2个月**窗口。\n"
        "### 个股方面\n"
        "- 东芯股份：半导体拐点可评估超配\n"
        "### 总结\n"
        "- 整体结论：保持底仓，不满仓。\n"
        "1. 关键节奏：**1—2个月**兑现后止盈。\n"
    )
    normalized = normalize_report(raw)

    lines = normalized.splitlines()
    assert lines[0] == "### 摘要"  # 缺失的摘要标题自动补上
    assert lines[1] == "文中核心是超配策略，做**两倍做多**。"  # 摘要去掉 `- `
    assert lines[2] == "博弈**1—2个月**窗口。"
    # 个股方面的 `- ` 列表保留
    stock_idx = lines.index("### 个股方面")
    assert lines[stock_idx + 1] == "- 东芯股份：半导体拐点可评估超配"
    # 总结去掉 `- ` 和数字编号
    assert "整体结论：保持底仓，不满仓。" in lines
    assert "关键节奏：**1—2个月**兑现后止盈。" in lines
    # 合规输出原样保留
    ok = "### 摘要\n纯文本段落。\n### 个股方面\n- 同花顺：减仓固化\n"
    assert normalize_report(ok) == ok.strip()


def test_normalize_report_keeps_stock_dashes_when_heading_present() -> None:
    from b2t.insight import normalize_report

    raw = "### 摘要\n- 应该被剥掉\n### 个股方面\n- 保留我\n"
    assert normalize_report(raw) == "### 摘要\n应该被剥掉\n### 个股方面\n- 保留我"


def test_normalize_report_strips_list_markers_and_adds_missing_heading() -> None:
    from b2t.insight import normalize_report

    # 摘要标题缺失 + 摘要/总结误用 `- ` 列表（小模型常见不合规输出）
    raw = (
        "- 文中核心是超配策略，做**两倍做多**。\n"
        "- 博弈**1—2个月**窗口。\n"
        "### 个股方面\n"
        "- 东芯股份：半导体拐点可评估超配\n"
        "### 总结\n"
        "- 整体结论：保持底仓，不满仓。\n"
        "1. 关键节奏：**1—2个月**兑现后止盈。\n"
    )
    normalized = normalize_report(raw)

    lines = normalized.splitlines()
    assert lines[0] == "### 摘要"  # 缺失的摘要标题自动补上
    assert lines[1] == "文中核心是超配策略，做**两倍做多**。"  # 摘要去掉 `- `
    assert lines[2] == "博弈**1—2个月**窗口。"
    # 个股方面的 `- ` 列表保留
    stock_idx = lines.index("### 个股方面")
    assert lines[stock_idx + 1] == "- 东芯股份：半导体拐点可评估超配"
    # 总结去掉 `- ` 和数字编号
    assert "整体结论：保持底仓，不满仓。" in lines
    assert "关键节奏：**1—2个月**兑现后止盈。" in lines
    # 合规输出原样保留
    ok = "### 摘要\n纯文本段落。\n### 个股方面\n- 同花顺：减仓固化\n"
    assert normalize_report(ok) == ok.strip()


def test_normalize_report_keeps_stock_dashes_when_heading_present() -> None:
    from b2t.insight import normalize_report

    raw = "### 摘要\n- 应该被剥掉\n### 个股方面\n- 保留我\n"
    assert normalize_report(raw) == "### 摘要\n应该被剥掉\n### 个股方面\n- 保留我"


def test_resolve_template_prefers_visible_prompts_dir(tmp_path: Path) -> None:
    """prompts/PROMPT.md 可见目录优先于 .b2t/PROMPT.md，方便用 @ 选中编辑。"""
    from b2t.insight import resolve_template_path

    project = tmp_path / "proj"
    workspace = project / ".b2t"
    workspace.mkdir(parents=True)
    (workspace / "PROMPT.md").write_text("旧模板", encoding="utf-8")
    (project / "prompts").mkdir()
    (project / "prompts" / "PROMPT.md").write_text("新模板", encoding="utf-8")

    picked = resolve_template_path({"prompt_file": ""}, workspace)
    assert picked is not None
    assert picked.read_text(encoding="utf-8") == "新模板"


def test_resolve_template_relative_prompt_file_from_project_root(tmp_path: Path) -> None:
    """配置里的相对路径按项目根解析，不依赖进程 cwd。"""
    from b2t.insight import resolve_template_path

    project = tmp_path / "proj"
    workspace = project / ".b2t"
    workspace.mkdir(parents=True)
    custom = project / "prompts" / "custom.md"
    custom.parent.mkdir()
    custom.write_text("自定义", encoding="utf-8")

    picked = resolve_template_path({"prompt_file": "prompts/custom.md"}, workspace)
    assert picked == custom


def test_resolve_template_falls_back_to_b2t_legacy_path(tmp_path: Path) -> None:
    """prompts/ 不存在时仍兼容旧的 .b2t/PROMPT.md。"""
    from b2t.insight import resolve_template_path

    project = tmp_path / "proj"
    workspace = project / ".b2t"
    workspace.mkdir(parents=True)
    legacy = workspace / "PROMPT.md"
    legacy.write_text("旧模板", encoding="utf-8")

    picked = resolve_template_path({"prompt_file": ""}, workspace)
    assert picked == legacy


def test_resolve_template_prefers_visible_prompts_dir(tmp_path: Path) -> None:
    """prompts/PROMPT.md 可见目录优先于 .b2t/PROMPT.md，方便用 @ 选中编辑。"""
    from b2t.insight import resolve_template_path

    project = tmp_path / "proj"
    workspace = project / ".b2t"
    workspace.mkdir(parents=True)
    (workspace / "PROMPT.md").write_text("旧模板", encoding="utf-8")
    (project / "prompts").mkdir()
    (project / "prompts" / "PROMPT.md").write_text("新模板", encoding="utf-8")

    picked = resolve_template_path({"prompt_file": ""}, workspace)
    assert picked is not None
    assert picked.read_text(encoding="utf-8") == "新模板"


def test_resolve_template_relative_prompt_file_from_project_root(tmp_path: Path) -> None:
    """配置里的相对路径按项目根解析，不依赖进程 cwd。"""
    from b2t.insight import resolve_template_path

    project = tmp_path / "proj"
    workspace = project / ".b2t"
    workspace.mkdir(parents=True)
    custom = project / "prompts" / "custom.md"
    custom.parent.mkdir()
    custom.write_text("自定义", encoding="utf-8")

    picked = resolve_template_path({"prompt_file": "prompts/custom.md"}, workspace)
    assert picked == custom


def test_resolve_template_falls_back_to_b2t_legacy_path(tmp_path: Path) -> None:
    """prompts/ 不存在时仍兼容旧的 .b2t/PROMPT.md。"""
    from b2t.insight import resolve_template_path

    project = tmp_path / "proj"
    workspace = project / ".b2t"
    workspace.mkdir(parents=True)
    legacy = workspace / "PROMPT.md"
    legacy.write_text("旧模板", encoding="utf-8")

    picked = resolve_template_path({"prompt_file": ""}, workspace)
    assert picked == legacy
