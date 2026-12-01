# 通知
import time
import hmac
import hashlib
import base64
import os
import sys
import urllib.parse
from pathlib import Path

import requests
import json


def _locate_conf() -> None:
    """把 conf.py 所在目录放到 sys.path 最前面，供下面的 `from conf import ...` 使用。

    conf.py 默认放在 .b2t/ 下（与 config.json 同目录，被 .gitignore 忽略，
    密钥不会进版本库）；也可用 B2T_CONF_DIR 指向别处，或直接放在项目根。
    """
    here = Path(__file__).resolve().parent
    candidates = []
    env = os.getenv("B2T_CONF_DIR", "").strip()
    if env:
        candidates.append(Path(env).expanduser())
    candidates += [here.parent / ".b2t", here.parent, here]
    for directory in candidates:
        if (directory / "conf.py").is_file():
            if str(directory) not in sys.path:
                sys.path.insert(0, str(directory))
            return


_locate_conf()

from conf import ding_key_list, error_key  # noqa: E402

send_key = {}
ding_key = {}
ding_key_benben = {}
ding_key_test = {}
ding_key_debug = {}
ad = {}
# 设置超时时间


class TimeoutSession(requests.Session):
    def __init__(self, default_timeout=(3, 10)):
        super().__init__()
        self.default_timeout = default_timeout

    def request(self, *args, **kwargs):
        if "timeout" not in kwargs:
            kwargs["timeout"] = self.default_timeout
        return super().request(*args, **kwargs)


requests_session = TimeoutSession(default_timeout=(5, 12))

push_text_len = 120
global_headers = {'Content-Type': 'application/json'}
DING_URL = 'https://oapi.dingtalk.com/robot/send?access_token='

def push_error(type, text, link=None, desc=None):
    token = error_key
    url = 'https://api2.pushdeer.com/message/push'
    desp = ''
    if desc:
        desp = desp + "#### 帖子: " + desc + " \n "
    if link:
        desp = desp + f'#### [直达链接]({link})'
    data = {
        'pushkey': token,
        'text': type + ': ' + text,
        'desp': desp
    }
    requests_session.post(url, data)

# ---- 重大故障告警：同一天只发一次，避免轰炸 ----
_fatal_alert_day = None


def push_fatal_once(reason: str = "") -> bool:
    """服务重大故障时调用 push_error 通知，一天内只发第一条。

    触发方：常驻循环里连续重试失败 / 未捕获异常。普通单次失败不告警。
    返回是否真的发送了。
    """
    global _fatal_alert_day
    today = time.strftime("%Y%m%d")
    if _fatal_alert_day == today:
        return False
    _fatal_alert_day = today
    try:
        push_error('异常', '虾星球AI分析服务故障,请登录服务器查看日志', desc=reason or None)
        return True
    except Exception:  # noqa: BLE001 - 告警通道挂了也不能影响主流程
        return False

def get_dingding_sign(secret):
    # 获取当前时间戳（毫秒）
    timestamp = str(round(time.time() * 1000))
    # 计算签名
    secret_enc = secret.encode('utf-8')
    string_to_sign = f"{timestamp}\n{secret}"
    string_to_sign_enc = string_to_sign.encode('utf-8')
    hmac_code = hmac.new(secret_enc, string_to_sign_enc,
                         digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))

    return f'&timestamp={timestamp}&sign={sign}'

def resolve_tokens(UP,token_keys=[]):
    keys = token_keys if len(token_keys) > 0 else UP['keys']
    resolved = []
    for key in keys:
        current = next(
            (item1 for item1 in ding_key_list if item1['mid'] == key), None)
        if not (current and UP['mid'] in current['ups']):
            continue
        for raw in current['ding_keys']:
            token, _, secret = raw.partition('&&')
            resolved.append({
                'remark': current.get('remark', ''),
                'token': token,
                'secret': secret,
                'ad': current.get('ad', False),
            })
    return resolved


def push_dingding_sign_by_up(UP, msg_data, token_keys=[]):
    """按 UP 配置把消息推到对应的钉钉机器人。

    msg_data: {label, title, content, img, link}，正文拼装规则见下方 text 组装。
    返回每个机器人的发送结果 [{"remark", "errcode", "errmsg"}]，errcode == 0 表示成功；
    没有匹配到任何机器人时返回空列表（调用方据此判断「未配置」）。
    """
    global DING_URL
    global push_text_len
    global global_headers
    targets = resolve_tokens(UP,token_keys)

    results = []
    for target in targets:
        url = DING_URL + target['token'] + get_dingding_sign(target['secret'])

        title_temp = msg_data['label'] + ' ' + msg_data['title']

        title = f'{title_temp} {msg_data["content"]}'

        title = title[0:push_text_len]
        text = ''
        if bool(title_temp.strip()):
            text = f'##### **{ title_temp.strip() }**'
        if msg_data.get("content"):
            text = f'{text} \n\n {msg_data["content"]}'

        if msg_data.get('link'):
            text = f'{text} \n\n [直达链接]({msg_data["link"]})'
        if msg_data.get('img'):
            text = f'{text} \n\n ![图片]({msg_data["img"]})'
        if ad.get('ad_info'):
            if target['ad']:
                text = f'{text} \n\n {ad["ad_info"]}'

        data = {
            "msgtype": "markdown",
            "markdown": {
                "title": title,
                "text": text
            }
        }
        remark = target['remark']
        try:
            resp = requests_session.post(url, json.dumps(data), headers=global_headers)
        except requests.RequestException as exc:
            results.append({"remark": remark, "errcode": -1, "errmsg": f"请求失败：{exc}"})
            continue
        try:
            payload = resp.json()
        except ValueError:
            payload = {"errcode": -1, "errmsg": f"HTTP {resp.status_code} 返回非 JSON"}
        results.append({
            "remark": remark,
            "errcode": payload.get("errcode"),
            "errmsg": payload.get("errmsg", ""),
        })
    return results