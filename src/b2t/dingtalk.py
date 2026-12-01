"""钉钉通知：统一走 script/push.py 的 push_dingding_sign_by_up(UP, msg_data, token_keys)。

机器人 token / 加签 secret / 分组映射全部由 .b2t/conf.py 提供：

    .b2t/conf.py        up_list（UP 列表，每项带 keys 指向要推的机器人组）
                        ding_key_list（机器人组：token&&secret / remark / ups）
                        error_key（pushdeer，本项目未用）
    script/push.py      push_dingding_sign_by_up(UP, msg_data)（发送实现）

**推送哪个群由 UP 决定**：UP["keys"] 里的每个分组名去 ding_key_list 里找，
且要求该分组的 ups 里包含 UP["mid"]，两者都命中才会发（push.py 的 resolve_tokens）。
所以同一个 UP 想推两个群就写 keys=['ding_key_debug', 'ding_key_all']。

本模块只做「按路径加载 + 选 UP + 结果校验 + 错误翻译」，不重复拼正文：
正文格式（`##### **标题**` + 正文 + 图片）由 push.py 负责，与 xiaxingqiu_ai_parse 一致。
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any


class DingTalkError(RuntimeError):
    """钉钉推送失败。"""


# 加载结果按 (push.py, conf.py) 路径缓存，避免每次推送都重新 exec
_MODULE_CACHE: dict[tuple[str, str], tuple[Any, Any]] = {}


def _project_root() -> Path:
    """仓库根目录：B2T_PROJECT_ROOT 优先，否则按本文件位置推断（src/b2t/dingtalk.py → 上三级）。"""
    env = os.getenv("B2T_PROJECT_ROOT", "").strip()
    if env:
        return Path(env).expanduser()
    return Path(__file__).resolve().parents[2]


def push_script_path() -> Path:
    """script/push.py 的位置，可用 B2T_PUSH_SCRIPT 覆盖。"""
    env = os.getenv("B2T_PUSH_SCRIPT", "").strip()
    return Path(env).expanduser() if env else _project_root() / "script" / "push.py"


def conf_script_path() -> Path:
    """conf.py 的位置，默认 .b2t/conf.py，可用 B2T_CONF_DIR 指向别的目录。"""
    env = os.getenv("B2T_CONF_DIR", "").strip()
    if env:
        return Path(env).expanduser() / "conf.py"
    return _project_root() / ".b2t" / "conf.py"


def _load_modules() -> tuple[Any, Any]:
    """按路径加载 script/push.py 和 conf.py，返回 (push_module, conf_module)。

    push.py 里是 `from conf import ...`，而 conf.py 放在 .b2t/ 下（不是包），
    所以只能先按路径把它塞进 sys.modules，否则导入会失败。
    """
    push_path = push_script_path()
    conf_path = conf_script_path()
    key = (str(push_path), str(conf_path))
    cached = _MODULE_CACHE.get(key)
    if cached is not None:
        return cached

    if not conf_path.is_file():
        raise DingTalkError(f"找不到机器人配置：{conf_path}（需要 up_list / ding_key_list）")
    if not push_path.is_file():
        raise DingTalkError(f"找不到钉钉推送脚本：{push_path}")

    try:
        conf_spec = importlib.util.spec_from_file_location("conf", conf_path)
        if conf_spec is None or conf_spec.loader is None:
            raise DingTalkError(f"无法加载配置文件：{conf_path}")
        conf_module = importlib.util.module_from_spec(conf_spec)
        sys.modules["conf"] = conf_module
        conf_spec.loader.exec_module(conf_module)

        spec = importlib.util.spec_from_file_location("b2t_push", push_path)
        if spec is None or spec.loader is None:
            raise DingTalkError(f"无法加载推送脚本：{push_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules["b2t_push"] = module
        spec.loader.exec_module(module)
    except DingTalkError:
        raise
    except Exception as exc:  # noqa: BLE001 - 用户配置文件语法错等，统一翻译成可读错误
        raise DingTalkError(f"加载钉钉推送模块失败（{conf_path}）：{exc}") from exc

    _MODULE_CACHE[key] = (module, conf_module)
    return module, conf_module


def _load_push_module() -> Any:
    """只要 push.py 模块（测试里替换 requests_session.post 时用）。"""
    return _load_modules()[0]


def reset_cache() -> None:
    """清空已加载的模块（配置文件改动后、或测试里切换 B2T_CONF_DIR 时用）。"""
    _MODULE_CACHE.clear()


# --------------------------------------------------------------------------- UP 选择


def load_up_list() -> list[dict[str, Any]]:
    """conf.py 的 up_list：要监控/推送的 UP 列表（每项带 mid 与 keys）。"""
    try:
        conf_module = _load_modules()[1]
    except DingTalkError:
        return []
    items = getattr(conf_module, "up_list", None)
    if not isinstance(items, list):
        return []
    ups: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        up = dict(item)
        # push.py 里是 UP['keys']，缺这个键会 KeyError；这里统一补成列表，
        # 空列表走到 resolve_tokens 就是「没配机器人」，报错信息更清楚
        up.setdefault("keys", [])
        ups.append(up)
    return ups


def _match(value: Any) -> str:
    """统一成可比较的字符串：conf.py 里 mid 可能是 int，monitor 传的可能是 str。"""
    if value is None:
        return ""
    text = str(value).strip()
    # 防止 525121722.0 这类浮点形态
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    return text


def resolve_up(mid: Any = "", name: str = "") -> dict[str, Any] | None:
    """按 B 站 mid 定位 conf.py up_list 里的条目；mid 对不上时退化为比对 UP 名。

    找不到返回 None（调用方据此决定是回退到 up_list[0] 还是跳过推送）。
    """
    ups = load_up_list()
    if not ups:
        return None
    target = _match(mid)
    if target:
        for up in ups:
            if _match(up.get("mid")) == target:
                return up
    wanted = (name or "").strip()
    if wanted:
        for up in ups:
            names = {str(up.get("upName") or "").strip(), str(up.get("name") or "").strip()}
            if wanted in names:
                return up
    return None


def default_up() -> dict[str, Any] | None:
    """没有 mid 时用哪个 UP：up_list 第一项。

    手动提交（网页表单）没有 mid，只能落到这个兜底；监控提交一定带 mid，
    会走 resolve_up 精确定位，不受影响。
    """
    ups = load_up_list()
    return ups[0] if ups else None


def up_display_name(up: dict[str, Any] | None) -> str:
    if not up:
        return ""
    return str(up.get("upName") or up.get("name") or up.get("mid") or "").strip()


# --------------------------------------------------------------------------- 推送


def resolve_targets(up: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """这个 UP 会推给哪些机器人；不传 up 则用 up_list[0]。

    conf.py 缺失、up_list 未配、或 keys/ups 对不上时返回空列表。
    """
    try:
        module = _load_modules()[0]
    except DingTalkError:
        return []
    target = up if isinstance(up, dict) else default_up()
    if not target:
        return []
    try:
        return list(module.resolve_tokens(target))
    except (AttributeError, KeyError, IndexError, TypeError):
        # 老版本 push.py 没有 resolve_tokens，或 conf.py 结构不对
        return []


def is_configured(up: dict[str, Any] | None = None) -> bool:
    """这个 UP 是否至少有一个可推送的机器人（替代原来「有没有填 dingtalk_webhook」）。"""
    return bool(resolve_targets(up))


def push_notification(
    msg_data: dict[str, Any],
    up: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """推送一条 markdown 通知给 up 对应的机器人，返回每个机器人的结果。

    up 取自 .b2t/conf.py 的 up_list 条目（用 resolve_up() 按 mid 拿）。不传时
    回退到 up_list[0]——网页手动提交没有 mid，只能走这个兜底。

    msg_data 字段（与 xiaxingqiu_ai_parse 的调用约定一致）：
        label   标题，渲染成正文首行 `##### **label**`
        title   附加在 label 后的补充词，一般留空
        content 正文；留空则只有标题
        img     图片公网 URL；推送后追加 `![图片](url)`
        link    可选，追加「直达链接」

    所有机器人 errcode 均为 0 才算成功；任一失败抛 DingTalkError，
    一个机器人都没匹配到时也抛错（避免「以为推了其实没推」）。
    """
    module = _load_modules()[0]
    target = up if isinstance(up, dict) else default_up()
    if not target:
        raise DingTalkError(
            "没有可用的 UP 配置：检查 .b2t/conf.py 的 up_list 是否为空"
        )

    results = list(module.push_dingding_sign_by_up(target, msg_data) or [])
    if not results:
        name = up_display_name(target) or "未命名 UP"
        raise DingTalkError(
            f"「{name}」没有匹配到任何钉钉机器人：检查 conf.py 里该 UP 的 keys "
            f"是否出现在 ding_key_list 的 ups 中（当前 keys={target.get('keys') or []}）"
        )

    failed = [item for item in results if item.get("errcode") != 0]
    if failed:
        detail = "；".join(
            f"{item.get('remark') or '未命名群'}: [{item.get('errcode')}] {item.get('errmsg', '')}"
            for item in failed
        )
        raise DingTalkError(f"钉钉推送被拒绝：{detail}")
    return results
