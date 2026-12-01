"""钉钉推送接线测试：b2t.dingtalk 适配层 → script/push.py → 请求体格式 / 按 UP 分流。

用临时 conf.py（B2T_CONF_DIR 指过去）隔离真实机器人配置，
并把 requests_session.post 换成假实现，**不会真的发消息**。

临时 conf 里两个 UP 各自指向不同群：
    mid 525121722（莫大韭菜） → keys=['ding_key_debug'] → 调试通知群
    mid 11473291 （笨笨的韭菜）→ keys=['ding_key_all']   → 阿B通知群
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from b2t import dingtalk

CONF_TEMPLATE = """
up_list = [
    {{"id": "0", "name": "莫大韭菜", "mid": "525121722",
      "series_id": "2825125", "current_mid": "475429635", "keys": ["ding_key_debug"]}},
    {{"id": "1", "name": "笨笨的韭菜", "mid": "11473291",
      "series_id": "4447627", "current_mid": "475429635", "keys": ["ding_key_all"]}},
]

ding_key_list = [
    {{"id": "0", "mid": "ding_key_debug", "ding_keys": ["token_debug&&SECdebug"],
      "remark": "调试通知群", "ups": {debug_ups}}},
    {{"id": "1", "mid": "ding_key_all", "ding_keys": ["token_all&&SECall"],
      "remark": "阿B通知群", "ups": {all_ups}}},
]

error_key = ""
"""

DEFAULT_UPS = {"debug_ups": ["525121722"], "all_ups": ["11473291"]}


class _FakeResponse:
    status_code = 200

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


@pytest.fixture
def make_conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """生成临时 conf.py 并把 B2T_CONF_DIR 指过去。

    关键字参数可覆盖各分组的 ups，用来制造「配置对不上」的场景。
    """

    def _make(**ups: list[str]) -> Path:
        conf_dir = tmp_path / "conf"
        conf_dir.mkdir(exist_ok=True)
        mapping = {**DEFAULT_UPS, **ups}
        (conf_dir / "conf.py").write_text(
            CONF_TEMPLATE.format(
                debug_ups=json.dumps(mapping["debug_ups"]),
                all_ups=json.dumps(mapping["all_ups"]),
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("B2T_CONF_DIR", str(conf_dir))
        dingtalk.reset_cache()
        return conf_dir

    yield _make
    dingtalk.reset_cache()


def _capture(module: Any, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """把 post 换掉，抓住实际会发出去的 JSON body。"""
    sent: list[dict[str, Any]] = []

    def _post(url: str, data: str | None = None, **kwargs: Any) -> _FakeResponse:
        sent.append({"url": url, "body": json.loads(data or "{}")})
        return _FakeResponse({"errcode": 0, "errmsg": "ok"})

    monkeypatch.setattr(module.requests_session, "post", _post)
    return sent


def _msg(**overrides: str) -> dict[str, str]:
    payload = {
        "label": "AI概要.视频(B站)-笨笨的韭菜-2026年11月1日21点场 周日",
        "title": "",
        "content": "",
        "img": "https://img.example.com/reports/a.png",
    }
    payload.update(overrides)
    return payload


# --------------------------------------------------------------------------- 正文格式


def test_push_builds_heading_then_image(make_conf, monkeypatch: pytest.MonkeyPatch) -> None:
    """正文 = `##### **label**` + 图片，标题不能再丢（钉钉气泡只渲染 text）。"""
    make_conf()
    sent = _capture(dingtalk._load_push_module(), monkeypatch)

    results = dingtalk.push_notification(_msg())

    assert results == [{"remark": "调试通知群", "errcode": 0, "errmsg": "ok"}]
    assert len(sent) == 1
    body = sent[0]["body"]
    assert body["msgtype"] == "markdown"
    assert body["markdown"]["text"] == (
        "##### **AI概要.视频(B站)-笨笨的韭菜-2026年11月1日21点场 周日**"
        " \n\n ![图片](https://img.example.com/reports/a.png)"
    )
    # 会话列表用的 title 与正文首行标题一致（push.py 会带尾空格，strip 后比较）
    assert body["markdown"]["title"].strip() == _msg()["label"]


def test_push_url_carries_token_and_sign(make_conf, monkeypatch: pytest.MonkeyPatch) -> None:
    make_conf()
    sent = _capture(dingtalk._load_push_module(), monkeypatch)

    dingtalk.push_notification(_msg())

    url = sent[0]["url"]
    assert url.startswith("https://oapi.dingtalk.com/robot/send?access_token=token_debug")
    assert "&timestamp=" in url and "&sign=" in url


def test_push_includes_report_when_no_image(make_conf, monkeypatch: pytest.MonkeyPatch) -> None:
    """没配公网图片时正文带报告原文。"""
    make_conf()
    sent = _capture(dingtalk._load_push_module(), monkeypatch)

    dingtalk.push_notification(_msg(content="### 摘要\n内容", img=""))

    text = sent[0]["body"]["markdown"]["text"]
    assert text.startswith("##### **AI概要")
    assert "### 摘要" in text
    assert "![图片]" not in text


def test_errcode_nonzero_raises(make_conf, monkeypatch: pytest.MonkeyPatch) -> None:
    """钉钉返回 errcode != 0（如关键词校验不过）必须抛错，不能当成已推送。"""
    make_conf()
    module = dingtalk._load_push_module()
    monkeypatch.setattr(
        module.requests_session,
        "post",
        lambda *a, **k: _FakeResponse({"errcode": 310000, "errmsg": "keywords not in content"}),
    )

    with pytest.raises(dingtalk.DingTalkError, match="310000"):
        dingtalk.push_notification(_msg())


# --------------------------------------------------------------------------- 按 UP 分流


def test_resolve_up_matches_bilibili_mid(make_conf) -> None:
    """按 B 站 mid 能定位到 up_list 里对应的条目。"""
    make_conf()
    up = dingtalk.resolve_up("525121722")
    assert up is not None and up["name"] == "莫大韭菜"
    # int 也认（config 里可能写成数字）
    assert dingtalk.resolve_up(11473291)["name"] == "笨笨的韭菜"


def test_resolve_up_falls_back_to_name(make_conf) -> None:
    """没有 mid 时按 UP 名匹配（手动提交 / 旧产物只有 uploader）。"""
    make_conf()
    up = dingtalk.resolve_up("", "笨笨的韭菜")
    assert up is not None and up["mid"] == "11473291"
    assert dingtalk.resolve_up("", "不存在的UP") is None


def test_each_up_pushes_to_its_own_robot(make_conf, monkeypatch: pytest.MonkeyPatch) -> None:
    """UP 不同 → 落到不同群；这是本次改造的核心（push_dingding_sign_by_up 的第一个参数）。"""
    make_conf()
    sent = _capture(dingtalk._load_push_module(), monkeypatch)

    mo = dingtalk.push_notification(_msg(), up=dingtalk.resolve_up("525121722"))
    ben = dingtalk.push_notification(_msg(), up=dingtalk.resolve_up("11473291"))

    assert mo == [{"remark": "调试通知群", "errcode": 0, "errmsg": "ok"}]
    assert ben == [{"remark": "阿B通知群", "errcode": 0, "errmsg": "ok"}]
    assert "token_debug" in sent[0]["url"]
    assert "token_all" in sent[1]["url"]


def test_push_without_up_uses_first_up_as_fallback(
    make_conf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不传 UP（网页手动提交没有 mid）时回退 up_list[0]，不能静默不发。"""
    make_conf()
    sent = _capture(dingtalk._load_push_module(), monkeypatch)

    dingtalk.push_notification(_msg())

    assert len(sent) == 1 and "token_debug" in sent[0]["url"]


def test_is_configured_per_up(make_conf) -> None:
    make_conf()
    assert dingtalk.is_configured(dingtalk.resolve_up("525121722")) is True
    assert dingtalk.is_configured(dingtalk.resolve_up("11473291")) is True


def test_ups_mismatch_means_not_configured(make_conf) -> None:
    """分组的 ups 里没有这个 mid 时不会静默发送，而是判定该 UP 未配置。"""
    make_conf(debug_ups=["999999"])  # 莫大韭菜的 mid 是 525121722
    up = dingtalk.resolve_up("525121722")
    assert dingtalk.is_configured(up) is False
    with pytest.raises(dingtalk.DingTalkError, match="没有匹配到任何钉钉机器人"):
        dingtalk.push_notification(_msg(), up=up)


def test_missing_conf_is_not_configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("B2T_CONF_DIR", str(tmp_path / "nope"))
    dingtalk.reset_cache()
    assert dingtalk.is_configured() is False
    assert dingtalk.resolve_up("525121722") is None
    with pytest.raises(dingtalk.DingTalkError, match="找不到机器人配置"):
        dingtalk.push_notification(_msg())
