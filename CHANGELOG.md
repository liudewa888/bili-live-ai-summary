# 更新日志

## 未发布

### 监控 UP 列表统一到 .b2t/conf.py（移除 config.json → insight.monitor_ups）

- **移除** `config.json → insight.monitor_ups`；要监控的 UP 改由 `.b2t/conf.py` 的 `up_list` 提供（与钉钉推送共用同一份配置，改一处即可）
- `monitor.py` 新增 `--conf`（默认 `.b2t/conf.py`，支持 `B2T_CONF_DIR`），只从 `config.json` 读 `insight.bili_video_base_url`
- `up_list` 每项的 `mid` / `series_id` 写 int 或 str 都能用，读入时统一规整为字符串（否则 state 的 key 会飘，同一 UP 被当成两个桶）
- 启动日志会打印每个 UP 的 `mid / series_id / current_mid` 以及推给哪些钉钉分组（`keys`）
- 钉钉推送改为**按 UP 分流**：`push_dingding_sign_by_up(UP, msg_data, token_keys=[])` 的第一个参数取 `up_list` 里对应的条目
  - `b2t.dingtalk` 新增 `resolve_up(mid, name)` / `load_up_list()` / `default_up()`；`push_notification(msg_data, up=...)`、`is_configured(up)`、`resolve_targets(up)` 都接受 UP
  - 洞察流程按 metadata 里的 `monitor.mid` 定位 UP，找不到时（网页手动提交）回退 `up_list[0]` 并打一条 WARNING
  - `insight.json` 增加 `mid` 字段，复用旧产物补推时也能定位到正确的群

### 钉钉通知改用 script/push.py（机器人配置移到 .b2t/conf.py）

- **移除** `config.json → insight.dingtalk_webhook / dingtalk_secret`（含 `B2T_DING_WEBHOOK` / `B2T_DING_SECRET` 环境变量）
- **移除** 旧的 `b2t.dingtalk.push_markdown()` / `push_text()` / `build_webhook_url()`，改为调用 `script/push.py` 的 `push_dingding_sign_by_up()`
- 机器人 token / 加签 secret / 分组映射全部由 `.b2t/conf.py` 提供（`up_list` + `ding_key_list`），与 `xiaxingqiu_ai_parse` 一致；该目录被 `.gitignore` 忽略，密钥不进版本库
- `b2t.dingtalk` 只剩适配层：按路径加载 `script/push.py`（先把 `conf.py` 注册为 `sys.modules["conf"]`）、校验 `errcode`、翻译错误；`is_configured()` 取代「有没有填 webhook」的判断
- 正文格式由 `push.py` 负责：`##### **label**` 首行标题 + 正文 + `![图片](url)`；`insight.build_dingtalk_markdown()` 换成 `build_dingtalk_msg_data()`，只产出 `{label, title, content, img}`
- `push.py` 的 `push_dingding_sign_by_up()` 现在返回每个机器人的 `{remark, errcode, errmsg}`，无匹配机器人时返回空列表（不再静默成功）

### 海报页脚文案

- 页脚由「图片由大模型分析生成，不构成投资建议。」改为「大模型分析生成，不构成投资建议。」（去掉冗余的「图片由」，居中位置与字号不变）

### 最小 API 模式（默认开启，B2T_WEB_UI=1 才有完整界面）

- **默认**只暴露任务相关接口：`GET /health`、`POST /api/tasks/transcribe`、`GET /api/tasks`、`GET /api/tasks/{task_id}`（查进度）；Web UI 与管理路由对外一律 404（非 GET/POST 方法 405）
- 需要完整 Web 界面时显式开启：`B2T_WEB_UI=1 python main.py`（Windows 双击启动的 `start_web.bat` 已内置该变量）
- 启动时若处于最小模式，控制台会打印提示
- 实现为 ASGI 中间件白名单（`_ApiOnlyMiddleware`），不删任何路由代码；`create_app` 另有 `full_ui=` 参数供测试显式指定

### 外部程序对接（UP 动态监控 → 转写）

- `POST /api/tasks/transcribe` 原生接受监控程序的载荷 `{link, title, time, upName, mid}`：
  - `link` 等价 `source`（带 `?spm_id_from=` 等查询参数也能解析）；两者都缺返回 400
  - `title` 覆盖下载器抓到的标题（转写稿/音频文件名用它）
  - `time`（发布日期）用于产物命名时间戳（`标题-YYYYMMDD-HHMMSS.txt`），不再拿当前时间冒充发布日期；洞察海报主标题日期也随之正确
  - `upName` 优先于下载器抓取的 UP 名（海报 kicker）；`mid` 一并存档
  - 全部字段原样写入 metadata JSON 的 `monitor` 键，可追溯
- 透传链路：`web.py`（`TranscribeTaskRequest.monitor_meta()`）→ `tasks.py`（`submit_transcription(source_meta=)`）→ `pipeline.py`（`transcribe(source_meta=)`，`_parse_publish_time` 支持多种日期格式，解析失败回退当前时间）
- 不传监控字段时行为完全不变；`provider/model/prompt` 仍可覆盖

### 多模型配置（一次只用一个）

- `config.json` 的 `insight` 段支持配置**多个大模型**，用 `active_model` 指定当前生效的那一个：

  ```json
  "insight": {
    "active_model": "deepseek",
    "models": {
      "deepseek": { "base_url": "https://api.deepseek.com/v1", "api_key": "sk-...", "model": "deepseek-chat" },
      "qwen":     { "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "api_key": "...", "model": "qwen-max" }
    }
  }
  ```
- 没有单独的单模型开关：用哪个只由 `active_model`（或单次 `--model`）决定，一次只用一个
- 解析优先级：`--model 别名`（单次覆盖）→ `active_model` → 没写 `active_model` 时用第一个字段齐全的模型；别名不存在或字段没填全会直接报错并列出可用别名（不会静默回退到别的模型）
- 新增 `bili-live-ai-summary models`：列出所有模型、字段是否齐全，并用 `●` 标出当前生效的那个
- 新增 `bili-live-ai-summary switch <别名>`：切换生效模型（只写入 `active_model`）
- `bili-live-ai-summary insight --model <别名>`（`-m`）可临时改用别的模型，不改配置
- 旧配置（只写 `llm_base_url` / `llm_api_key` / `llm_model`）无需迁移，自动视为别名 `default`；`B2T_LLM_*` 环境变量仍最高优先级
- 洞察结果 JSON 增加 `model_alias` 字段，便于追溯本次用的是哪个配置项

### AI 洞察

- 海报版式对齐设计稿：**纯白背景**；首行蓝色竖线小标显示 **`brand-UP名` 拼接**（如 `视频AI概要(B站)-笨笨的韭菜`；取 `metadata.download.uploader`，取不到 UP 名时只显示 brand）；主标题为**粗黑「日期 + 周几」**（如 `2026-10-26 周一`，与正文左对齐，不居中），同行右侧蓝色**模型名与日期垂直居中**（按墨迹高度对齐中线）
- 大模型只返回 Markdown（提示词末尾统一追加格式约束：不要图片/图片链接/HTML/JSON/代码块），正文里的 `**加粗**` 由程序渲染成**黑色粗体**（可用 `B2T_POSTER_BOLD_FONT` 指定粗体字体）
- 正文换行加入避头点处理，`。，、；：！？）】` 等标点不再单独落到行首；`>` 引用行按普通段落渲染，不再画出 `>` 符号
- 新增 `bili-live-ai-summary insight <转写稿> --debug`（`-d`）调试模式：
  - 产物改写入 `.b2t/debug/`，每次只落盘两个文件：模型分析结果（`*.json`）与海报（`*.png`）
  - 即使配置了钉钉 webhook 也**绝不推送**
- 钉钉消息**只发报告正文**，另有公网前缀时附海报图片链接；不再附「海报已保存：本地路径」提示与「> 标题 —— 由 bili-live-ai-summary 自动生成」署名行
- 洞察产物按**日期时间命名**（如 `2026-10-27-120303.json/.png`，取转写稿末尾时间戳，缺失时用文件时间），不再用视频标题做文件名
- 海报完全按模型返回的 markdown 渲染：**所有 `- ` 列表项（含「个股|模块」分区）统一用蓝色圆点 + 20px 缩进正文**，换行次行与正文左对齐
- 页脚「图片由大模型分析生成，不构成投资建议。」**不再画上方分割线**，改为固定在图片底部、水平居中
- 未配置公网前缀时，钉钉消息仅含报告正文（海报在本地 `.b2t/insights/`）

### 火山引擎云端方案

- 支持两种识别协议，按 `resource_id` 自动切换：
  - `volc.bigasr.auc_turbo` → 极速版，单次请求同步返回（≤100MB / ≤2h）
  - `volc.seedasr.auc` → 标准版 2.0，submit 后轮询 query（≤512MB / ≤5h，实测 5 分钟音频约 27 秒返回）
- 新增 `src/b2t/binaries.py`：ffmpeg / ffprobe 按「环境变量 → PATH → 项目 `bin/` 目录」依次查找，`ffmpeg.exe` 放进项目即可，无需改系统 PATH
- `doctor` 与音频提取统一走新的查找逻辑，并提示可用的 `B2T_FFMPEG` 覆盖方式
- 火山引擎极速版上传前自动压缩：音频超过 18MB 或格式不受支持时，转成 16k 单声道 mp3 再上传，避免撞 100MB 上限
- 火山引擎凭据支持环境变量 `B2T_VOLC_API_KEY` / `B2T_VOLC_APP_KEY` / `B2T_VOLC_ACCESS_KEY`，优先级高于 `config.json`，便于避免明文密钥
- 请求超时由 300s 提升到 600s；HTTP 非 200 时输出响应体，便于排查鉴权与权限问题
- 常见错误码（45000010 / 45000030 / 45000001 / 45000002 / 45000151）附带中文处理建议
- 新增 `bili-live-ai-summary probe` 命令：控制台只显示产品名、看不到资源 ID，该命令用 1 秒静音音频逐个探测 Key 对已知资源（`volc.seedasr.auc` / `volc.bigasr.auc_turbo` 等）的授权情况，直接给出该填哪个 `resource_id`

### 下载器

- 默认只下载音频流（`bestaudio/best`），转写不再拉完整视频；`B2T_AUDIO_ONLY=0` 可切回视频模式
- yt-dlp 依赖下限提升到 `2026.10.21`，修复 B 站 wbi 签名变更导致的 HTTP 412

### 批量转写

- 新增 `bili-live-ai-summary batch` 命令，可从命令参数或文本文件批量提交多个输入
- Web/API 支持多行输入与批量任务提交
- 桌面窗口支持在输入框中粘贴多行来源并逐条处理

## 2026-04-10 (v0.3.0)

### 版本整理

- 将当前重构基线统一规范为 `0.3.0`

### CLI 体验优化

- 命令别名（tx / init / ui / srv / win / diag / lang）改为隐藏，不再重复显示在帮助列表中
- 主命令的帮助文案中以括号标注缩写，如"转写视频或音频（缩写: tx）"
- 添加 InquirerPy 依赖，替换 rich.prompt 的文本输入

### Bootstrap 初始化向导重写

- 语言和引擎选择改为箭头键 + 回车交互，取代手动输入
- 支持 checkbox 多选 provider：可同时启用多个转写引擎，按顺序逐个配置
- 支持 checkbox 多选 feature：可按需启用 `web / server / window`
- 只有选中的 provider 才会进入配置流程，不再无差别询问所有参数
- 配置文件新增 `enabled_providers` 字段，向后兼容旧配置
- 配置文件新增 `enabled_features` 字段
- Whisper 模型选择改为带说明的列表（tiny/base/small/medium/large）
- SenseVoice 语言选择改为带说明的下拉列表
- Bootstrap 可直接生成并执行 `uv sync --extra ...`
- 新增 `bootstrap --sync-only` 用于环境重同步

### i18n 文案优化

- 全面重写中英文文案，更自然、更口语化
- doctor 状态加上 ✓ / ✗ 符号
- 新增 whisper 模型描述、sensevoice 语言描述等辅助文案

### Web UI 重设计

- 使用 Tailwind CSS 重新设计 index.html 和 result.html
- 简约大方的现代风格，响应式布局
- 表单控件样式统一，结果页改为卡片式展示

## 2026-04-10

### 重构基础

- 建立 `src/b2t` 为核心目录，逐步替代旧脚本式结构
- 引入 CLI-first 架构，统一 `transcribe / web / server / window` 入口
- 下载流程统一收敛到 `yt-dlp`
- 新增 Bootstrap 初始化流程与本地配置文件机制

### Provider

- 接入本地 `whisper`
- 接入本地 `sensevoice`
- 增加火山引擎 Provider 骨架与配置项

### 交互与体验

- CLI 帮助信息改为中文优先
- 增加短命令别名：`tx / init / ui / srv / win / diag / lang`
- 增加 `language` / `lang` 命令
- Bootstrap 升级为交互式向导，并补充三类 Provider 说明
- Web UI 与 Tk Window 接入 i18n 文案

### 文档与仓库整理

- README 重新整理为中英双语门面
- 增加开发文档
- 将旧脚本与历史依赖迁移到 `archive/`
- 将 logo / favicon 等素材归档到 `assets/`
