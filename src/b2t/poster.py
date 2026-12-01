"""洞察报告渲染成图片：默认 Pillow 本地精确绘制，可选图片生成模型。

- local 模式：把大模型返回的 markdown 报告画成竖版卡片，中文用系统中文字体
- model 模式：OpenAI 兼容 images/generations 接口，失败时自动回退 local
"""

from __future__ import annotations

import base64
import io
import logging
import os
import re
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageDraw, ImageFont

from b2t.llm import normalize_images_endpoint

log = logging.getLogger(__name__)

# 海报左上角蓝色小标的默认品牌文案；实际值来自 config.json → insight.brand
DEFAULT_BRAND = "AI概要.视频(B站)"

# 字体候选：Windows -> Linux -> macOS，第一个存在的生效；B2T_POSTER_FONT 可覆盖
FONT_CANDIDATES = [
    os.getenv("B2T_POSTER_FONT", ""),
    os.getenv("REPORT_FONT", ""),
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
]

C_BG = (255, 255, 255)
C_CARD = (255, 255, 255)
C_TEXT = (28, 36, 48)
C_SUB = (123, 138, 160)
C_ACCENT = (47, 107, 255)
C_BODY = (59, 74, 99)
C_LINE = (236, 239, 244)
C_EMPH = (17, 24, 39)  # 重点文字：黑色加粗（与正文灰蓝区分）

# 粗体字体候选（用于 **加粗** 高亮）；找不到时退回常规字体，颜色仍醒目
BOLD_FONT_CANDIDATES = [
    os.getenv("B2T_POSTER_BOLD_FONT", ""),
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
    "/System/Library/Fonts/PingFang.ttc",
]

_FONT_FILE_CACHE: str | None = None
_BOLD_FONT_FILE_CACHE: str | None = None


def build_image_prompt(report: str) -> str:
    """把报告原文转成图片生成模型的提示词（锁定文字内容，防编造）。"""
    return f"""生成一张竖版信息图海报（1080x1920），中文，干净专业，浅色背景，卡片式布局，适合手机查看。

把下面的报告内容完整呈现在海报上：

{report}

【版面要求】
1. 顶部放报告主标题，各小节用卡片分区展示，条目清晰、留白充足。
2. 风格克制，不要插画人物、不要3D、不要夸张装饰。

【硬性约束】
只允许出现上面给出的文字，不得自行编造任何数字或结论；中文必须书写正确、无错字、无乱码。"""


def generate_by_model(
    report: str,
    out_path: Path,
    *,
    base_url: str,
    api_key: str,
    model: str,
    size: str = "1024x1792",
    timeout: int = 180,
    max_retries: int = 2,
) -> Path:
    """调图片生成模型出图；部分网关不支持 b64 返回，自动降级重试一次。"""
    endpoint = normalize_images_endpoint(base_url)
    if not (endpoint and api_key.strip() and model.strip()):
        raise RuntimeError("图片模型未配置：需要 image_base_url / image_api_key / image_model")
    payload: dict[str, Any] = {
        "model": model,
        "prompt": build_image_prompt(report),
        "n": 1,
        "size": size,
        "response_format": "b64_json",
    }
    headers = {"Authorization": f"Bearer {api_key.strip()}", "Content-Type": "application/json"}

    last_error: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            resp = requests.post(endpoint, json=payload, headers=headers, timeout=timeout)
            if resp.status_code >= 400 and "response_format" in payload:
                payload.pop("response_format", None)
                resp = requests.post(endpoint, json=payload, headers=headers, timeout=timeout)
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            items = resp.json().get("data") or []
            if not items:
                raise RuntimeError("返回无图片数据")
            item = items[0]
            if item.get("b64_json"):
                raw = base64.b64decode(item["b64_json"])
            elif item.get("url"):
                raw = requests.get(item["url"], timeout=timeout).content
            else:
                raise RuntimeError("返回既无 b64_json 也无 url")
            image = Image.open(io.BytesIO(raw)).convert("RGB")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            image.save(out_path, "PNG")
            return out_path
        except Exception as exc:  # noqa: BLE001 - 重试后统一抛出
            last_error = exc
            log.warning("图片生成失败（第 %d/%d 次）：%s", attempt, max_retries, exc)

    raise RuntimeError(f"图片模型生成失败：{last_error}")


def _font_file() -> str:
    global _FONT_FILE_CACHE
    if _FONT_FILE_CACHE is not None:
        return _FONT_FILE_CACHE
    for candidate in FONT_CANDIDATES:
        if candidate and Path(candidate).exists():
            _FONT_FILE_CACHE = candidate
            return candidate
    _FONT_FILE_CACHE = ""
    return ""


def _font(size: int) -> ImageFont.FreeTypeFont:
    path = _font_file()
    if path:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    log.warning("没找到可用的中文字体，回退 Pillow 默认字体，中文可能显示异常；可用 B2T_POSTER_FONT 指定")
    return ImageFont.load_default()


def _bold_font_file() -> str:
    global _BOLD_FONT_FILE_CACHE
    if _BOLD_FONT_FILE_CACHE is not None:
        return _BOLD_FONT_FILE_CACHE
    for candidate in BOLD_FONT_CANDIDATES:
        if candidate and Path(candidate).exists():
            _BOLD_FONT_FILE_CACHE = candidate
            return candidate
    # 没有粗体文件就复用常规字体（颜色仍然醒目）
    _BOLD_FONT_FILE_CACHE = _font_file()
    return _BOLD_FONT_FILE_CACHE


def _bold_font(size: int) -> ImageFont.FreeTypeFont:
    path = _bold_font_file()
    if path:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    return _font(size)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: Any, width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in str(text).split("\n"):
        current = ""
        for ch in paragraph:
            if draw.textlength(current + ch, font=font) <= width:
                current += ch
            else:
                lines.append(current)
                current = ch
        lines.append(current)
    return [line for line in lines if line] or [""]


def _strip_inline(text: str) -> str:
    """去掉 markdown 行内标记（加粗、斜体、行内代码、链接只留文字）。"""
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"\*([^*]+)\*", r"\1", text)
    text = text.replace("`", "")
    return text.strip()


def _rich_runs(text: str) -> list[tuple[str, bool]]:
    """把一行 markdown 拆成 (文字, 是否加粗) 片段；链接只留文字、去掉代码标记。"""
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    runs: list[tuple[str, bool]] = []
    pos = 0
    for match in re.finditer(r"\*\*(.+?)\*\*", text):
        if match.start() > pos:
            runs.append((text[pos : match.start()], False))
        runs.append((match.group(1), True))
        pos = match.end()
    if pos < len(text):
        runs.append((text[pos:], False))

    cleaned: list[tuple[str, bool]] = []
    for segment, bold in runs:
        segment = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"\1", segment).replace("`", "")
        if segment:
            cleaned.append((segment, bold))
    return cleaned or [("", False)]


def _rich_wrap(
    draw: ImageDraw.ImageDraw,
    runs: list[tuple[str, bool]],
    font_regular: Any,
    font_bold: Any,
    width: int,
) -> list[list[tuple[str, bool]]]:
    """按片段换行，保留每段的加粗属性，返回「行 -> 片段列表」。

    带简单避头点：标点不单独落到行首（允许略微超出宽度）。
    """
    lines: list[list[tuple[str, bool]]] = []
    current: list[tuple[str, bool]] = []
    current_w = 0.0
    no_line_start = "，。、；：！？）】》」』”’…%"

    for segment, bold in runs:
        font = font_bold if bold else font_regular
        buffer = ""
        for char in segment:
            char_w = draw.textlength(char, font=font)
            if current_w + char_w > width and (buffer or current):
                if char in no_line_start:
                    buffer += char
                    current_w += char_w
                    continue
                if buffer:
                    current.append((buffer, bold))
                    buffer = ""
                lines.append(current)
                current, current_w = [], 0.0
            buffer += char
            current_w += char_w
        if buffer:
            current.append((buffer, bold))

    if current:
        lines.append(current)
    return lines or [[("", False)]]


def _draw_runs(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    runs: list[tuple[str, bool]],
    font_regular: Any,
    font_bold: Any,
    color: tuple[int, int, int] = C_BODY,
    emph_color: tuple[int, int, int] = C_EMPH,
) -> None:
    """逐段绘制：加粗片段用粗体 + 醒目色，其余用常规文字色。"""
    cursor = x
    for segment, bold in runs:
        font = font_bold if bold else font_regular
        draw.text((cursor, y), segment, font=font, fill=emph_color if bold else color)
        cursor += draw.textlength(segment, font=font)


def _parse_blocks(report: str) -> list[tuple[str, int, str]]:
    """把 markdown 报告解析成渲染块：(kind, level, content)。

    kind: heading / bullet / para；bullet 的 level 1 表示二级缩进。
    标题去掉行内标记，正文保留 **加粗** 标记交给渲染阶段高亮。
    """
    blocks: list[tuple[str, int, str]] = []
    for raw in report.splitlines():
        if not raw.strip():
            continue
        line = raw.strip()
        # 引用块（> 文字）按普通段落渲染，去掉前缀符号
        quote = re.match(r"^>\s*(.*)$", line)
        if quote:
            if quote.group(1).strip():
                blocks.append(("para", 0, quote.group(1).strip()))
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading:
            blocks.append(("heading", len(heading.group(1)), _strip_inline(heading.group(2))))
            continue
        indent = len(raw) - len(raw.lstrip())
        bullet = re.match(r"^[-*•]\s+(.*)$", line)
        if bullet:
            blocks.append(("bullet", 1 if indent >= 2 else 0, bullet.group(1).strip()))
            continue
        blocks.append(("para", 0, line))
    return blocks


def _section_title(draw: ImageDraw.ImageDraw, x: int, y: int, text: str, font: Any) -> int:
    draw.rounded_rectangle((x, y + 4, x + 5, y + 22), radius=2, fill=C_ACCENT)
    draw.text((x + 14, y), text, font=font, fill=(51, 65, 92))
    return y + 44


def render_markdown_report(
    report: str,
    out_path: Path,
    *,
    title: str | None = None,
    brand: str = DEFAULT_BRAND,
    uploader: str = "",
    subtitle: str = "",
) -> Path:
    """把大模型返回的 markdown 报告画成竖版卡片，返回 PNG 路径。

    版式对齐设计稿：
    - 首行蓝色小标（竖线 + 「brand-UP名」，没有 UP 名时只显示 brand）
    - 主标题为粗黑日期，如「2026-10-27 周二」（title 传入）
    - 日期右侧同行显示蓝色小字模型名（subtitle）
    - 正文里的 **加粗** 渲染为黑色粗体（不再用红色）
    title 为空时才退化为「取报告第一个标题」作为大标题。
    """
    blocks = _parse_blocks(report)
    if not blocks:
        blocks = [("para", 0, "（空报告）")]

    width = 1080
    pad = 28
    inner = width - pad * 2

    body = blocks
    if not title:
        title = "内容速览"
        for i, (kind, _level, content) in enumerate(blocks):
            if kind == "heading":
                title = content
                body = blocks[i + 1 :]
                break

    f_kicker = _font(22)
    f_title = _bold_font(46)
    f_sub = _font(21)
    f_sec = _bold_font(26)
    f_body = _font(22)
    f_body_bold = _bold_font(22)
    f_small = _font(19)

    # 离屏测量
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))

    def _truncate(text: str, font: Any, max_width: int) -> str:
        if probe.textlength(text, font=font) <= max_width:
            return text
        while text and probe.textlength(text + "…", font=font) > max_width:
            text = text[:-1]
        return text + "…"

    subtitle = _truncate(subtitle.strip(), f_sub, 300)
    sub_w = probe.textlength(subtitle, font=f_sub) if subtitle else 0
    title_width = inner - (int(sub_w) + 22 if subtitle else 0)

    title_lines = _wrap(probe, title, f_title, title_width)
    header_h = len(title_lines) * 62

    body_measures: list[tuple[tuple[str, int, str], int, list[list[tuple[str, bool]]]]] = []
    for kind, level, content in body:
        if kind == "heading":
            body_measures.append(((kind, level, content), 62, [[(content, False)]]))
        elif kind == "bullet":
            text_width = inner - (72 if level else 52)
            lines = _rich_wrap(probe, _rich_runs(content), f_body, f_body_bold, text_width)
            body_measures.append(((kind, level, content), len(lines) * 34 + 8, lines))
        else:
            lines = _rich_wrap(probe, _rich_runs(content), f_body, f_body_bold, inner - 52)
            body_measures.append(((kind, level, content), len(lines) * 34 + 14, lines))

    body_height = sum(measure for _, measure, _ in body_measures)
    height = (
        40
        + 38          # 蓝色小标
        + header_h
        + 24
        + body_height
        + 60          # 页脚
    )
    img = Image.new("RGB", (width, height), C_BG)
    draw = ImageDraw.Draw(img)

    y = 40
    # 蓝色小标：竖线 + 文字（brand-UP名 拼接；没有 UP 名时只显示 brand）
    uploader = uploader.strip()
    kicker = f"{brand}-{uploader}" if uploader else brand
    draw.rounded_rectangle((pad, y + 3, pad + 4, y + 23), radius=2, fill=C_ACCENT)
    draw.text((pad + 14, y), kicker, font=f_kicker, fill=C_ACCENT)
    y += 38

    title_top = y
    # 模型名与日期行垂直居中：按两段文字的墨迹高度对齐中线
    sub_gap = 16
    sub_dy = 0.0
    if subtitle:
        t_bbox = probe.textbbox((0, 0), title_lines[-1], font=f_title)
        s_bbox = probe.textbbox((0, 0), subtitle, font=f_sub)
        title_ink_h = t_bbox[3] - t_bbox[1]
        sub_ink_h = s_bbox[3] - s_bbox[1]
        sub_dy = t_bbox[1] + (title_ink_h - sub_ink_h) / 2 - s_bbox[1]
    for i, line in enumerate(title_lines):
        line_w = draw.textlength(line, font=f_title)
        if subtitle and i == len(title_lines) - 1:
            draw.text((pad, y), line, font=f_title, fill=C_TEXT)
            draw.text((pad + line_w + sub_gap, y + sub_dy), subtitle, font=f_sub, fill=C_ACCENT)
        else:
            draw.text((pad, y), line, font=f_title, fill=C_TEXT)
        y += 62

    y = title_top + header_h + 24

    for (kind, level, content), block_h, lines in body_measures:
        if kind == "heading":
            # 三级标题样式：加粗 26px + 加长蓝色竖条，和正文加粗明显区分
            draw.rounded_rectangle((pad, y + 3, pad + 6, y + 27), radius=3, fill=C_ACCENT)
            draw.text((pad + 16, y), content, font=f_sec, fill=C_TEXT)
            y += 48
        elif kind == "bullet":
            # 统一按 markdown 列表渲染：所有分区（含个股/模块）都是蓝点 + 缩进正文
            x = pad + (20 if level else 0)
            draw.ellipse((x + 2, y + 10, x + 12, y + 20), fill=C_ACCENT if not level else C_SUB)
            for runs in lines:
                _draw_runs(draw, x + 20, y + 2, runs, f_body, f_body_bold)
                y += 34
            y += 8
        else:
            for runs in lines:
                _draw_runs(draw, pad + 6, y + 2, runs, f_body, f_body_bold)
                y += 34
            y += 14

    # 页脚：不画分割线，固定贴在图片底部并水平居中
    footer = "大模型分析生成，不构成投资建议。"
    footer_w = draw.textlength(footer, font=f_small)
    draw.text(((width - footer_w) / 2, height - 44), footer, font=f_small, fill=C_SUB)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG")
    log.info("本地渲染报告完成：%s（%sx%s）", out_path.name, *img.size)
    return out_path


def render_poster(
    report: str,
    out_path: Path,
    *,
    mode: str = "local",
    image_cfg: dict[str, Any] | None = None,
    title: str | None = None,
    brand: str = DEFAULT_BRAND,
    uploader: str = "",
    subtitle: str = "",
) -> tuple[Path, str]:
    """返回 (图片路径, 实际使用的模式)；model 失败自动回退 local。"""
    mode = (mode or "local").lower()
    if mode == "model" and image_cfg:
        try:
            return (
                generate_by_model(
                    report,
                    out_path,
                    base_url=str(image_cfg.get("base_url", "")),
                    api_key=str(image_cfg.get("api_key", "")),
                    model=str(image_cfg.get("model", "")),
                    size=str(image_cfg.get("size", "1024x1792")),
                    timeout=int(image_cfg.get("timeout", 180)),
                    max_retries=int(image_cfg.get("max_retries", 2)),
                ),
                "model",
            )
        except Exception as exc:  # noqa: BLE001 - 兜底优先于报错
            log.error("图片模型出图失败，改用本地绘制：%s", exc)
    elif mode == "model":
        log.warning("图片模型未配置，改用本地绘制")
    return (
        render_markdown_report(
            report,
            out_path,
            title=title,
            brand=brand,
            uploader=uploader,
            subtitle=subtitle,
        ),
        "local",
    )
