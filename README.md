# bili-live-ai-summary

**bili-live-ai-summary** 是一个把 Bilibili 视频转成文字的命令行工具。

贴一个 Bilibili 链接或 BV 号进去，它会自动下载视频、提取音频、跑语音识别，最后输出一份文字稿。支持多种转写引擎，可以在本地离线跑，也可以接云端服务。

除了命令行，还附带了简单的 Web 界面和桌面窗口，方便不习惯终端的用户使用。

## 支持的转写引擎

| 引擎 | 类型 | 说明 |
| --- | --- | --- |
| **Whisper** | 本地模型 | OpenAI 开源的语音识别模型，离线运行，通用性强 |
| **SenseVoice** | 本地模型 | 阿里云开源本地语音识别模型，中文识别效果好 |
| **火山引擎** | 云端 API | 字节跳动旗下的商用语音识别服务，识别很准很推荐 |

## 快速开始

### 安装

需要 Python 3.10–3.12 和 [uv](https://docs.astral.sh/uv/)。

`uv` 是一个现代化的 Python 包管理工具，速速扔掉你手中的 Conda、Anaconda、venv和pip吧！

```bash
cd bili-live-ai-summary
uv sync
```

这只会安装核心依赖。转写引擎和额外功能需要通过 extras 安装，比如要用 Whisper 和 Web 界面：

```bash
uv sync --extra whisper --extra web
```

可选的 extras：`whisper`、`sensevoice`、`volcengine`、`web`、`server`。可以暂时不用安装，详看下方的初始化文档。

### 初始化配置

第一次运行时会自动弹出配置向导，也可以手动运行：

```bash
uv run bili-live-ai-summary init
```

向导会引导你选择语言、转写引擎和额外功能，最后告诉你需要运行什么安装命令。

### 转写视频

```bash
uv run bili-live-ai-summary tx "https://www.bilibili.com/video/BV1kfDTBXEfu"
```

也可以传本地文件：

```bash
uv run bili-live-ai-summary tx ./my-video.mp4
```

指定引擎和模型：

```bash
uv run bili-live-ai-summary tx "BV1kfDTBXEfu" --provider whisper --model medium
```

批量提交多条输入：

```bash
uv run bili-live-ai-summary batch "BV1kfDTBXEfu" "https://www.bilibili.com/video/BV1xx411c7XD"
```

也可以用文本文件，每行一个 BV、链接或本地文件路径：

```bash
uv run bili-live-ai-summary batch --file sources.txt
```

## 命令一览

| 命令 | 缩写 | 说明 |
| --- | --- | --- |
| `bili-live-ai-summary transcribe` | `tx` | 转写视频或音频 |
| `bili-live-ai-summary batch` | - | 批量转写多条输入 |
| `bili-live-ai-summary bootstrap` | `init` | 配置向导 |
| `bili-live-ai-summary web` | `ui` | 启动 Web 界面 |
| `bili-live-ai-summary server` | `srv` | 启动服务模式 |
| `bili-live-ai-summary window` | `win` | 启动桌面窗口 |
| `bili-live-ai-summary doctor` | `diag` | 检查运行环境 |
| `bili-live-ai-summary language` | `lang` | 切换界面语言 |

```bash
uv run bili-live-ai-summary --help
```

## Web 界面 & 服务模式

启动 Web 界面（浏览器访问）：

```bash
uv run bili-live-ai-summary ui
```

以服务模式运行（适合 Docker 或局域网部署）：

```bash
uv run bili-live-ai-summary srv --host 0.0.0.0 --port 8000
```

*注意，项目暂时未对Docker或服务器类型的长时间运行做任何优化，请暂时使用本地端*

## 项目结构

```text
bili-live-ai-summary/
├── main.py / window.py       兼容旧版的命令行、窗口入口
├── pyproject.toml            项目元数据与依赖（whisper / sensevoice / volcengine / web / server 等 extras）
├── uv.lock                   依赖锁定文件
├── start_web.bat / transcribe.bat   Windows 下的一键启动脚本
├── bin/                      内置 ffmpeg.exe 等外部二进制
├── prompts/PROMPT.md         AI 洞察所用提示词
├── script/push.py            钉钉推送脚本
├── src/b2t/                  核心代码
│   ├── cli.py                命令行入口（typer）
│   ├── __main__.py           python -m b2t 入口
│   ├── pipeline.py           端到端转写流水线：下载 → 抽音频 → 转写 → 落盘 → 洞察 → 索引
│   ├── factory.py            按引擎 / 模型组装 Pipeline（下载器 + 转写器）
│   ├── downloaders/          下载器：抽象基类 + yt-dlp 实现
│   ├── transcribers/         转写器：抽象基类 + Whisper / SenseVoice / 火山引擎实现
│   ├── templates/            Web 页面模板（首页 / 批量 / 任务 / 视频）
│   ├── web.py                FastAPI Web UI 与 REST API
│   ├── window_app.py         tkinter 桌面窗口
│   ├── tasks.py              异步任务服务（线程池 + 进度记录）
│   ├── database.py           SQLite 持久化（视频 / 转写版本 / 任务）
│   ├── library.py            工作区媒体库与转写版本管理
│   ├── models.py             核心数据结构（dataclass）
│   ├── config.py             工作区目录与路径配置
│   ├── user_config.py        用户配置 config.json 读写
│   ├── bootstrap.py          首次初始化 / 配置向导
│   ├── i18n.py               中英文国际化
│   ├── inputs.py             输入解析（BV 号 / 链接 / 本地文件）
│   ├── binaries.py           ffmpeg / ffprobe 定位
│   ├── progress.py           进度区间与进度快照
│   ├── cli_progress.py       命令行进度条渲染
│   ├── insight.py            AI 洞察：提示词 → 大模型 → 海报 → 推送
│   ├── poster.py             洞察报告渲染为海报图片
│   ├── llm.py                OpenAI 兼容大模型客户端
│   ├── publish.py            直播回放日期 / 场次文案解析
│   ├── dingtalk.py           钉钉通知封装
│   └── cleanup.py            中间媒体文件定期清理
├── tests/                    pytest 自动化测试
├── docs/                     开发文档与 API 文档
├── archive/                  旧版脚本与历史依赖（不再维护）
└── assets/                   素材目录（当前为空）
```

核心调用链：`cli.py`（或 `web.py` / `window_app.py`）→ `tasks.py` → `factory.py` → `pipeline.py` → `downloaders/` + `transcribers/`，产物由 `database.py` 和 `library.py` 落库索引。
