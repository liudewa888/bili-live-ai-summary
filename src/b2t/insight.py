"""转写稿 AI 洞察：转写文本 + 提示词 → 大模型 → 报告渲染成图片 → 钉钉推送。

流程（任一外部环节失败不会丢已有产物，错误统一抛 RuntimeError）：
1. 读取转写稿，套用提示词模板（prompts/PROMPT.md 优先，其次 .b2t/PROMPT.md，最后内置模板）
2. 调 OpenAI 兼容大模型，返回 markdown 报告原文（不强制 JSON，忠实保留模型输出）
3. Pillow 把报告渲染成竖版图片，落盘 .b2t/insights/
4. 推送钉钉：走 script/push.py 的 push_dingding_sign_by_up，机器人来自 .b2t/conf.py。
   配置了 image_public_url 时正文只有「标题 + 海报图」（与 xiaxingqiu_ai_parse 一致），
   未配置时把报告原文放进 content，此时消息里无法带图。

调试模式（--debug）：产物写入 .b2t/debug/，额外保存拼好的提示词与钉钉消息预览，
且不推送钉钉。
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from b2t.dingtalk import is_configured, push_notification, resolve_up, up_display_name
from b2t.llm import ChatClient
from b2t.poster import DEFAULT_BRAND, render_poster
from b2t.publish import format_publish_label, parse_publish_datetime
from b2t.user_config import InsightConfig

log = logging.getLogger(__name__)

DEFAULT_PROMPT = """你是一名专业的内容分析师。下面是一段 B 站视频的语音转写稿，可能存在同音字错误和口语化表达，请先自行纠正理解。

你的任务：
1. 提炼视频的核心内容，输出一份结构清晰的 Markdown 报告
2. 只依据转写稿本身，不得编造转写稿中没有的信息
3. 语言精炼，每条要点不超过 60 字

报告格式（Markdown）：
## 摘要
（100 字以内的一段话）

## 核心要点
- 要点 1
- 要点 2
- 要点 3

## 结论
（作者结论或观点倾向，60 字以内）

## 风险提示
（风险或免责说明；转写稿没有相关内容则写「视频未涉及」）

转写稿如下：

{transcript}"""

MAX_TRANSCRIPT_CHARS = 45000

# 统一追加在提示词末尾的输出约束：只要 markdown；分节统一用 ###；加粗只标短核心词
FORMAT_RULES = """

【输出格式要求（务必遵守）】
1. 只输出 Markdown 正文；不要输出图片、图片链接、HTML、JSON、表格，也不要用代码块包裹整篇内容。
2. 分节标题统一用三级标题 `###`（如 `### 个股|模块`），不要用 `#` 或 `##`；不要用一整行加粗冒充标题。
3. 摘要部分不要写「摘要」这个小节标题，直接从 `-` 要点开始；所有要点、个股条目、总结都要用 `- ` 逐条列出，不要写成整段。
4. 加粗只包住 2–6 个字的核心词或数字本身（如 **超配策略**、**1—2个月**），每条要点最多 2 处；不要整句加粗，不要把括号说明或「股票名+括号」一起加粗，也不要给「案例」「板块」这类空泛词加粗。
"""


class InsightError(RuntimeError):
    """洞察流水线失败。"""


@dataclass(slots=True)
class InsightResult:
    insight_path: Path
    poster_path: Path
    poster_mode: str
    pushed_dingtalk: bool
    report: str
    model: str
    image_url: str = ""
    debug: bool = False


def _env(name: str, fallback: str) -> str:
    return os.getenv(name, "").strip() or fallback


_TIMESTAMP_SUFFIX = re.compile(r"-\d{8}-\d{6}$")
_STEM_TIMESTAMP = re.compile(r"-(\d{8})-(\d{6})$")
_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _display_title(stem: str) -> str:
    """转写稿文件名去掉结尾的时间戳，作为海报/钉钉标题。"""
    return _TIMESTAMP_SUFFIX.sub("", stem).strip() or stem


_STOCK_SECTION = "个股方面"
_HEADING_RE = re.compile(r"^#{1,6}\s*")
_LIST_PREFIX_RE = re.compile(r"^(?:[-*•·]|\d+[.、．)])\s*")


def normalize_report(report: str) -> str:
    """对模型输出做确定性规范化，保证海报渲染格式稳定。

    提示词要求的格式小模型（deepseek-flash 等）经常执行不到位：
    漏掉 `### 摘要` 标题、在摘要/总结里也用 `- ` 列表。这里统一修正：
    - 只有「个股方面」小节保留 `- ` 列表，其余小节剥掉行首的列表符号；
    - 第一个 `###` 标题之前的内容视为摘要，缺标题时自动补 `### 摘要`。
    内容原样保留，只动格式符号。
    """
    section = "摘要"  # 第一个标题之前的内容按摘要处理
    out: list[str] = []
    for line in report.splitlines():
        stripped = line.strip()
        if _HEADING_RE.match(stripped):
            section = _HEADING_RE.sub("", stripped).strip()
            out.append(stripped)
            continue
        if section != _STOCK_SECTION and stripped:
            stripped = _LIST_PREFIX_RE.sub("", stripped)
        out.append(stripped)
    text = "\n".join(out).strip()
    if not text.startswith("#"):
        text = "### 摘要\n" + text
    return text


def build_output_stem(transcript_path: Path) -> str:
    """产物命名用日期时间（如 2026-10-27-120303），不拿视频标题当文件名。

    优先取转写稿文件名末尾的 YYYYMMDD-HHMMSS；没有则用文件修改时间，最后退回当前时间。
    """
    transcript_path = Path(transcript_path)
    match = _STEM_TIMESTAMP.search(transcript_path.stem)
    if match:
        day, clock = match.group(1), match.group(2)
        return f"{day[:4]}-{day[4:6]}-{day[6:8]}-{clock}"
    try:
        stamp = datetime.fromtimestamp(transcript_path.stat().st_mtime)
    except OSError:
        stamp = datetime.now()
    return stamp.strftime("%Y-%m-%d-%H%M%S")


def load_video_info(transcript_path: Path, metadata_dir: Path) -> dict[str, str]:
    """从同名 metadata JSON 取视频标题、UP 名、mid、发布时刻与生成时间；缺失时返回空值。

    外部监控程序（pipeline.metadata["monitor"]）预传的 title/uploader/mid/publish_time
    优先于下载器抓取值。mid 用来在 .b2t/conf.py 的 up_list 里定位该 UP，
    从而决定钉钉消息推到哪个群。
    """
    info = {"title": "", "uploader": "", "mid": "", "generated_at": "", "publish_time": ""}
    path = Path(metadata_dir) / f"{Path(transcript_path).stem}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return info
    download = data.get("download") or {}
    monitor = data.get("monitor") or {}
    info["title"] = str(monitor.get("title") or download.get("title") or "").strip()
    info["uploader"] = str(monitor.get("uploader") or download.get("uploader") or "").strip()
    info["mid"] = str(monitor.get("mid") or "").strip()
    info["generated_at"] = str(data.get("generated_at") or "")
    # 发布时刻：监控传入优先，其次 pipeline 从【直播回放】标题截取后写在顶层
    info["publish_time"] = str(monitor.get("publish_time") or data.get("publish_time") or "").strip()
    return info


def build_meta_lines(stem: str, generated_at: str, model: str, publish_time: str = "") -> list[str]:
    """海报标题右侧的小字：日期 / 周几 / 分析模型。

    publish_time 非空（监控程序给的发布时刻，或从标题解析出来）时，
    首行用中文文案「2026年10月27日22点场」；否则退回文件名里的日期（2026-10-27）。
    """
    stamp: datetime | None = parse_publish_datetime(publish_time) if publish_time else None
    label = format_publish_label(stamp) if stamp is not None else ""
    if stamp is None:
        match = _STEM_TIMESTAMP.search(stem)
        if match:
            try:
                stamp = datetime.strptime(match.group(1), "%Y%m%d")
            except ValueError:
                stamp = None
    if stamp is None and generated_at:
        try:
            stamp = datetime.fromisoformat(generated_at)
        except ValueError:
            stamp = None
    if stamp is None:
        stamp = datetime.now()
    lines = [label or stamp.strftime("%Y-%m-%d"), _WEEKDAYS[stamp.weekday()]]
    if model:
        lines.append(model)
    return lines


def resolve_effective_config(cfg: InsightConfig, model_alias: str | None = None) -> dict[str, str]:
    """合并环境变量与 config.json，环境变量优先（避免密钥明文落盘）。

    多模型：由 `cfg.resolve_model(model_alias)` 决定本次用哪一个（一次只有一个），
    别名不存在 / 字段没填全时抛出带可用列表的 ValueError。
    """
    resolved = cfg.resolve_model(model_alias)
    return {
        "llm_alias": resolved.alias,
        "llm_base_url": resolved.base_url,
        "llm_api_key": resolved.api_key,
        "llm_model": resolved.model,
        "image_base_url": _env("B2T_IMAGE_BASE_URL", cfg.image_base_url),
        "image_api_key": _env("B2T_IMAGE_API_KEY", cfg.image_api_key),
        "image_model": _env("B2T_IMAGE_MODEL", cfg.image_model),
        "image_public_url": _env("B2T_IMAGE_PUBLIC_URL", cfg.image_public_url),
        "brand": _env("B2T_BRAND", cfg.brand).strip() or DEFAULT_BRAND,
        "prompt_file": cfg.prompt_file.strip(),
        "poster_mode": (cfg.poster_mode or "local").strip(),
        "image_size": cfg.image_size.strip() or "1024x1792",
    }


def load_prompt_template(cfg: InsightConfig, workspace_root: Path) -> str:
    """自定义提示词模板优先级：配置文件 > prompts/PROMPT.md > .b2t/PROMPT.md > 内置模板。

    模板里用 {transcript} 占位符标记转写稿插入位置；没写占位符则自动追加到末尾。
    """
    effective = resolve_effective_config(cfg)
    path = resolve_template_path(effective, workspace_root)
    if path is not None:
        return path.read_text(encoding="utf-8")
    return DEFAULT_PROMPT


def resolve_template_path(effective: dict[str, str], workspace_root: Path) -> Path | None:
    """定位生效的提示词模板文件；都没有则返回 None（使用内置模板）。

    优先级：配置文件 prompt_file > <项目根>/prompts/PROMPT.md > <工作区>/.b2t/PROMPT.md。
    第二项放在可见目录里，方便用 `@` 选中编辑（`.b2t/` 是隐藏目录且被 .gitignore 忽略，
    文件选择器索引不到）；第三项保留以兼容旧布局。相对路径按项目根（工作区的父目录）解析。
    """
    workspace_root = Path(workspace_root)
    project_root = workspace_root.parent
    candidates = (
        effective["prompt_file"],
        str(project_root / "prompts" / "PROMPT.md"),
        str(workspace_root / "PROMPT.md"),
    )
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if not path.is_absolute():
            path = project_root / path
        if path.is_file() and path.read_text(encoding="utf-8").strip():
            return path
    return None


def build_llm_prompt(template: str, transcript_text: str) -> str:
    text = transcript_text.strip()
    if len(text) > MAX_TRANSCRIPT_CHARS:
        text = text[:MAX_TRANSCRIPT_CHARS] + "\n…（超出长度限制，已截断）"
    if "{transcript}" in template:
        return template.replace("{transcript}", text)
    # 模板没写占位符时，把转写稿追加在末尾，避免直接丢失输入
    return f"{template}\n\n转写稿如下：\n\n{text}"


def compose_prompt(template: str, transcript_text: str) -> str:
    """模板 + 转写稿 + 统一的输出格式约束（只要 markdown、重点加粗）。"""
    return build_llm_prompt(template, transcript_text) + FORMAT_RULES


def build_poster_url(image_public_url: str, poster_path: Path) -> str:
    """拼接海报公网链接；前缀支持 {filename} 占位符，未配置则返回空串。"""
    base = (image_public_url or "").strip()
    if not base:
        return ""
    if "{filename}" in base:
        return base.replace("{filename}", poster_path.name)
    return base.rstrip("/") + "/" + poster_path.name


def chat_report(prompt: str, *, effective: dict[str, str]) -> tuple[str, str]:
    """调用大模型，返回 (报告 markdown 原文, 模型名)。"""
    client = ChatClient(
        base_url=effective["llm_base_url"],
        api_key=effective["llm_api_key"],
        model=effective["llm_model"],
        # 不强制 JSON：报告是给人看的 markdown，忠实保留模型输出
        json_mode=False,
    )
    content = client.chat(
        [
            {"role": "user", "content": prompt},
        ]
    ).strip()
    if not content:
        raise InsightError("大模型返回了空报告")
    return content, client.model


def analyze_transcript(
    transcript_text: str,
    *,
    cfg: InsightConfig,
    workspace_root: Path,
    model_alias: str | None = None,
) -> tuple[str, str]:
    """调大模型分析转写稿，返回 (报告 markdown 原文, 模型名)。"""
    effective = resolve_effective_config(cfg, model_alias)
    template = load_prompt_template(cfg, workspace_root)
    prompt = compose_prompt(template, transcript_text)
    return chat_report(prompt, effective=effective)


DINGTALK_LABEL_PREFIX = DEFAULT_BRAND  # 兼容旧引用；实际值取 config.json → insight.brand
# 钉钉会话列表里的标题过长会被折叠，留个上限保证关键信息可见
DINGTALK_LABEL_MAX = 64


def build_dingtalk_label(title: str, uploader: str = "", brand: str = "") -> str:
    """钉钉消息标题（对应 msg_data.label）：<brand>-UP名称-视频title。

    brand 默认取 config.json 的 insight.brand（AI概要.视频(B站)）。
    缺 UP 名或标题时自动省略对应片段，不会出现多余的连字符。
    """
    prefix = (brand or "").strip() or DINGTALK_LABEL_PREFIX
    segments = [part.strip() for part in (uploader, title) if part and part.strip()]
    label = prefix if not segments else f"{prefix}-{'-'.join(segments)}"
    if len(label) > DINGTALK_LABEL_MAX:
        label = label[: DINGTALK_LABEL_MAX - 1] + "…"
    return label


def build_dingtalk_msg_data(
    report: str,
    poster_path: Path,
    *,
    image_public_url: str = "",
    label: str = "",
) -> dict[str, str]:
    """组装 push_dingding_sign_by_up 需要的 msg_data（正文格式由 script/push.py 负责）。

    配置了 image_public_url（海报公网可访问）时：标题 + 海报图片，不带报告文本；
    未配置时：标题 + 报告原文（自定义机器人无法上传本地图片）。
    """
    url = build_poster_url(image_public_url, poster_path)
    return {
        "label": " ".join((label or "").split()),  # 换行会截断钉钉标题行
        "title": "",
        "content": "" if url else report.rstrip(),
        "img": url,
    }


def run_insight(
    transcript_path: Path,
    *,
    cfg: InsightConfig,
    settings: Any,
    progress: Any = None,
    debug: bool = False,
    model_alias: str | None = None,
) -> InsightResult:
    """完整洞察流水线：分析 → 海报 → 钉钉。

    debug=True 时产物改写入 debug 目录（仅 json + png），且不推送钉钉。
    model_alias 指定本次用哪个已配置的模型（不传则用 config 里的 active_model）。
    """
    transcript_path = Path(transcript_path)
    if not transcript_path.is_file():
        raise InsightError(f"转写稿不存在：{transcript_path}")
    text = transcript_path.read_text(encoding="utf-8")
    if not text.strip():
        raise InsightError(f"转写稿为空：{transcript_path}")

    effective = resolve_effective_config(cfg, model_alias)

    push_enabled = os.getenv("B2T_DING_PUSH", "1").strip().lower() not in {"0", "false", "no", "off"}

    out_dir = Path(settings.debug_dir) if debug else Path(settings.insights_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = transcript_path.stem
    out_stem = build_output_stem(transcript_path)  # 产物按日期时间命名，不用视频标题
    display_title = _display_title(stem)
    insight_path = out_dir / f"{out_stem}.json"
    poster_path = out_dir / f"{out_stem}.png"

    # 已分析过（json+png 齐全）且开启复用：不再调模型，只在钉钉尚未推送时补推
    if not debug and _reuse_enabled() and insight_path.is_file() and poster_path.is_file():
        try:
            cached = json.loads(insight_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = {}
        if cached.get("report"):
            if progress is not None:
                progress.running("insight", message="insight_cached", indeterminate=True)
            return _finish_reused_insight(
                cached,
                insight_path=insight_path,
                poster_path=poster_path,
                poster_mode=str(cached.get("poster_mode") or "local"),
                effective=effective,
                push_enabled=push_enabled,
                progress=progress,
                debug=debug,
            )

    template_path = resolve_template_path(effective, settings.workspace_root)
    template = template_path.read_text(encoding="utf-8") if template_path else DEFAULT_PROMPT
    prompt = compose_prompt(template, text)

    if progress is not None:
        progress.running("insight", message="analyzing", indeterminate=True)
    report, model = chat_report(prompt, effective=effective)
    report = normalize_report(report)

    video_info = load_video_info(transcript_path, settings.metadata_dir)
    poster_title = video_info["title"] or display_title
    brand = effective.get("brand") or DEFAULT_BRAND
    meta_lines = build_meta_lines(
        stem, video_info["generated_at"], model, publish_time=video_info.get("publish_time", "")
    )
    headline = f"{meta_lines[0]} {meta_lines[1]}"  # 海报主标题：日期 + 周几
    insight_path.write_text(
        json.dumps(
            {
                "source": str(transcript_path),
                "model": model,
                "model_alias": effective.get("llm_alias", ""),
                "title": poster_title,
                "uploader": video_info["uploader"],
                "mid": video_info["mid"],
                "brand": brand,
                "meta": meta_lines,
                "prompt_file": str(template_path) if template_path else "内置模板",
                "generated_at": datetime.now().isoformat(),
                "debug": debug,
                "pushed_dingtalk": False,
                "report": report,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    if progress is not None:
        progress.running("insight", message="rendering_poster", indeterminate=True)
    image_cfg = {
        "base_url": effective["image_base_url"],
        "api_key": effective["image_api_key"],
        "model": effective["image_model"],
        "size": effective["image_size"],
    }
    poster_path, poster_mode = render_poster(
        report,
        poster_path,
        mode=effective["poster_mode"],
        image_cfg=image_cfg,
        title=headline,
        brand=brand,
        uploader=video_info["uploader"],
        subtitle=model,
    )

    image_url = build_poster_url(effective["image_public_url"], poster_path)
    # 消息标题（label）：<brand>-UP名称-视频title，作为钉钉正文首行加粗标题
    dingtalk_label = build_dingtalk_label(poster_title, video_info["uploader"], brand)
    msg_data = build_dingtalk_msg_data(
        report,
        poster_path,
        image_public_url=effective["image_public_url"],
        label=dingtalk_label,
    )

    # 推给哪个群由 UP 决定：按监控传来的 mid 去 .b2t/conf.py 的 up_list 里定位，
    # 找不到时（手动提交、或该 UP 没在 conf.py 里配）回退到 up_list[0]
    dingtalk_up = resolve_up(video_info.get("mid", ""), video_info["uploader"])
    if dingtalk_up is None and push_enabled and not debug:
        log.warning(
            "该视频的 UP（mid=%s / %s）不在 .b2t/conf.py 的 up_list 里，钉钉推送回退到 up_list[0]",
            video_info.get("mid") or "无",
            video_info["uploader"] or "未知",
        )

    pushed = False
    if not debug and push_enabled and is_configured(dingtalk_up):
        if progress is not None:
            progress.running("insight", message="pushing_dingtalk", indeterminate=True)
        push_notification(msg_data, up=dingtalk_up)
        log.info("钉钉已推送：UP=%s", up_display_name(dingtalk_up) or "up_list[0]（兜底）")
        pushed = True
    # 记录推送状态：下次复用本产物时据此判断不再重复发送
    _update_pushed_flag(insight_path, pushed)

    return InsightResult(
        insight_path=insight_path,
        poster_path=poster_path,
        poster_mode=poster_mode,
        pushed_dingtalk=pushed,
        report=report,
        model=model,
        image_url=image_url,
        debug=debug,
    )


def _finish_reused_insight(
    cached: dict[str, Any],
    *,
    insight_path: Path,
    poster_path: Path,
    poster_mode: str,
    effective: dict[str, str],
    push_enabled: bool,
    progress: Any = None,
    debug: bool = False,
) -> InsightResult:
    """复用已生成的洞察产物：不重调模型，只在钉钉尚未推送过时补推一次。"""
    already_pushed = bool(cached.get("pushed_dingtalk"))
    pushed = False
    image_url = build_poster_url(effective["image_public_url"], poster_path)
    # 旧产物可能没有 mid（本次改动前写入的），此时 resolve_up 会退化按 UP 名匹配
    dingtalk_up = resolve_up(
        str(cached.get("mid") or ""), str(cached.get("uploader") or "")
    )
    if not debug and push_enabled and is_configured(dingtalk_up) and not already_pushed:
        # 复用旧产物时同样按「<brand>-UP名称-视频title」拼标题，并写进正文首行
        label = build_dingtalk_label(
            str(cached.get("title") or ""),
            str(cached.get("uploader") or ""),
            str(cached.get("brand") or effective.get("brand") or ""),
        )
        msg_data = build_dingtalk_msg_data(
            str(cached.get("report", "")),
            poster_path,
            image_public_url=effective["image_public_url"],
            label=label,
        )
        if progress is not None:
            progress.running("insight", message="pushing_dingtalk", indeterminate=True)
        push_notification(msg_data, up=dingtalk_up)
        pushed = True
        _update_pushed_flag(insight_path, True)
    return InsightResult(
        insight_path=insight_path,
        poster_path=poster_path,
        poster_mode=poster_mode,
        pushed_dingtalk=pushed,
        report=str(cached.get("report", "")),
        model=str(cached.get("model", "")),
        image_url=image_url,
        debug=debug,
    )


def _update_pushed_flag(insight_path: Path, pushed: bool) -> None:
    """把钉钉推送状态写回洞察 json（写失败不影响主流程）。"""
    try:
        data = json.loads(insight_path.read_text(encoding="utf-8"))
        if data.get("pushed_dingtalk") == pushed:
            return
        data["pushed_dingtalk"] = pushed
        insight_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except (OSError, ValueError):
        pass


def _reuse_enabled() -> bool:
    """阶段性复用开关：B2T_REUSE_CACHE=0 强制全流程重跑。"""
    return os.getenv("B2T_REUSE_CACHE", "1").strip().lower() not in {"0", "false", "no", "off"}
