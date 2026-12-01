from __future__ import annotations

import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field

from b2t.database import AppDatabase
from b2t.i18n import tr
from b2t.inputs import parse_source_list
from b2t.library import WorkspaceLibrary
from b2t.models import TaskRecord
from b2t.publish import parse_publish_datetime
from b2t.tasks import TaskService


class TranscribeTaskRequest(BaseModel):
    """转写任务请求。

    兼容两种来源：
    - Web 表单/通用调用：`source` + `provider/model/prompt`
    - UP 动态监控程序：`link/title/upName/mid/bvid`（link 等价 source，
      其余字段作为「监控元数据」透传，用于产物命名、海报 UP 名等）

    监控程序可以不传 time：标题格式固定为「【直播回放】标题 2026年10月27日22点场」，
    这里会从标题里解析出发布时刻写进 publish_time。
    """

    model_config = ConfigDict(populate_by_name=True)

    source: str | None = None
    link: str | None = None
    # 不传时使用服务端默认（来自 config.json 的 default_provider/default_model），
    # 避免监控程序漏传参数时退化成 whisper 而失败。
    provider: str | None = None
    model: str | None = None
    prompt: str = ""
    title: str | None = None
    publish_time: str | None = Field(default=None, alias="time")
    uploader: str | None = Field(default=None, alias="upName")
    mid: str | None = None
    bvid: str | None = None
    # 充电专属 / 大会员视频需要登录 Cookie；格式 "SESSDATA=...; bili_jct=..."，
    # 也接受直接粘贴的 "Cookie: ..." 整串。只用于下载，不写入 metadata、不打日志。
    bili_cookie: str | None = Field(default=None, alias="biliCookie")

    def resolve_source(self) -> str:
        source = (self.source or self.link or "").strip()
        if not source:
            raise ValueError("source/link 不能同时为空")
        return source

    def resolve_cookie(self) -> str | None:
        """规范化 biliCookie：去掉可选的 'Cookie:' 前缀，空串返回 None。"""
        return _normalize_cookie_text(self.bili_cookie)

    def monitor_meta(self) -> dict[str, str]:
        """收集监控程序传来的元数据（只保留非空项）。"""
        meta: dict[str, str] = {}
        for key, value in (
            ("link", self.link),
            ("title", self.title),
            ("publish_time", self.publish_time),
            ("uploader", self.uploader),
            ("mid", self.mid),
            ("bvid", self.bvid),
        ):
            if value and value.strip():
                meta[key] = value.strip()
        # 没传 time 时从标题里解析发布时刻（标题最后一段就是时间）
        if "publish_time" not in meta:
            stamp = parse_publish_datetime(self.title or "")
            if stamp is not None:
                meta["publish_time"] = stamp.isoformat()
        return meta


class BatchTranscribeTaskRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    sources: list[str] | None = None
    source_text: str | None = None
    provider: str | None = None
    model: str | None = None
    prompt: str = ""
    bili_cookie: str | None = Field(default=None, alias="biliCookie")

    def resolve_cookie(self) -> str | None:
        return _normalize_cookie_text(self.bili_cookie)


class TranscriptUpdateRequest(BaseModel):
    text: str


class CategoryRequest(BaseModel):
    name: str | None = None
    category_id: int | None = None


class TagRequest(BaseModel):
    name: str | None = None
    tag_id: int | None = None


# 最小模式（B2T_API_ONLY=1）下放行的路由：(方法, 路径模板)
_API_ONLY_ROUTES: set[tuple[str, str]] = {
    ("GET", "/health"),
    ("POST", "/api/tasks/transcribe"),
    ("GET", "/api/tasks"),
    ("GET", "/api/tasks/{task_id}"),
}

_API_ONLY_METHODS = {"GET", "POST"}  # 其它方法（PUT/DELETE）一律 405


def _is_full_ui_mode(override: bool | None = None) -> bool:
    """是否启用完整 Web UI。

    默认（不设 B2T_WEB_UI）为最小 API 模式：只有 /health + 任务提交/查询，
    Web UI 与管理路由对外不可见。显式设置 B2T_WEB_UI=1 才开放完整界面。
    override 非 None 时直接采用调用方给出的值（测试/内部用）。
    """
    if override is not None:
        return override
    return os.getenv("B2T_WEB_UI", "").strip().lower() in {"1", "true", "yes", "on"}


def _match_api_only_route(method: str, path: str) -> bool:
    """精确匹配固定路径；{task_id} 模板匹配单段路径（不含 /）。"""
    if method not in _API_ONLY_METHODS:
        return False
    if (method, path) in _API_ONLY_ROUTES:
        return True
    prefix = "/api/tasks/"
    if (method, "/api/tasks/{task_id}") in _API_ONLY_ROUTES and path.startswith(prefix):
        remainder = path[len(prefix):]
        return bool(remainder) and "/" not in remainder
    return False


class _ApiOnlyMiddleware:
    """最小模式：非白名单路由一律 404/405，Web UI 与管理接口对外不可见。"""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            method = scope.get("method", "GET").upper()
            path = scope.get("path", "")
            if not _match_api_only_route(method, path):
                status = "405 Method Not Allowed" if method not in _API_ONLY_METHODS else "404 Not Found"
                body = b'{"detail":"route disabled (api-only mode)"}'
                await send(
                    {
                        "type": "http.response.start",
                        "status": int(status.split()[0]),
                        "headers": [(b"content-type", b"application/json")],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def create_app(
    *,
    task_service: TaskService,
    library: WorkspaceLibrary,
    database: AppDatabase,
    default_provider: str = "whisper",
    default_model: str = "small",
    language: str = "zh-CN",
    full_ui: bool | None = None,
) -> FastAPI:
    templates = Jinja2Templates(directory=str(Path(__file__).with_name("templates")))
    app = FastAPI(title="bili-live-ai-summary")

    if not _is_full_ui_mode(full_ui):
        app.add_middleware(_ApiOnlyMiddleware)

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "error": None,
                "values": {
                    "source": "",
                    "provider": default_provider,
                    "model": default_model,
                    "prompt": "",
                },
                "videos": database.list_videos(),
                "tasks": task_service.list_tasks()[:8],
                "lang": language,
                "t": lambda key, **kwargs: tr(language, key, **kwargs),
            },
        )

    @app.post("/transcribe", response_class=HTMLResponse)
    async def transcribe_from_form(
        request: Request,
        source: str = Form(...),
        provider: str = Form("whisper"),
        model: str = Form("small"),
        prompt: str = Form(""),
    ) -> HTMLResponse:
        try:
            sources = parse_source_list(source)
        except ValueError as exc:
            return templates.TemplateResponse(
                request,
                "index.html",
                {
                    "error": str(exc),
                    "values": {
                        "source": source,
                        "provider": provider,
                        "model": model,
                        "prompt": prompt,
                    },
                    "videos": database.list_videos(),
                    "tasks": task_service.list_tasks()[:8],
                    "lang": language,
                    "t": lambda key, **kwargs: tr(language, key, **kwargs),
                },
                status_code=400,
            )

        tasks = _submit_transcription_tasks(
            task_service,
            sources=sources,
            provider=provider,
            model=model,
            prompt=prompt,
        )
        if len(tasks) > 1:
            return templates.TemplateResponse(
                request,
                "batch.html",
                {
                    "tasks": [asdict(task) for task in tasks],
                    "lang": language,
                    "t": lambda key, **kwargs: tr(language, key, **kwargs),
                },
            )

        task = tasks[0]
        return templates.TemplateResponse(
            request,
            "task.html",
            {
                "task_id": task.id,
                "lang": language,
                "t": lambda key, **kwargs: tr(language, key, **kwargs),
            },
        )

    @app.get("/tasks/batch", response_class=HTMLResponse)
    async def batch_task_page(request: Request, ids: str = Query("")) -> HTMLResponse:
        task_ids = [task_id.strip() for task_id in ids.split(",") if task_id.strip()]
        tasks = []
        for task_id in task_ids:
            task = database.get_task(task_id)
            if task is not None:
                tasks.append(asdict(task))
        return templates.TemplateResponse(
            request,
            "batch.html",
            {
                "tasks": tasks,
                "lang": language,
                "t": lambda key, **kwargs: tr(language, key, **kwargs),
            },
        )

    @app.get("/tasks/{task_id}", response_class=HTMLResponse)
    async def task_page(request: Request, task_id: str) -> HTMLResponse:
        task = database.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        return templates.TemplateResponse(
            request,
            "task.html",
            {
                "task_id": task_id,
                "task": asdict(task),
                "lang": language,
                "t": lambda key, **kwargs: tr(language, key, **kwargs),
            },
        )

    @app.get("/videos/{video_id}", response_class=HTMLResponse)
    async def video_page(request: Request, video_id: int) -> HTMLResponse:
        video = database.get_video(video_id)
        if video is None:
            raise HTTPException(status_code=404, detail="video not found")
        transcript = library.load_active_transcript(video_id)
        versions = [asdict(version) for version in database.list_transcript_versions(video_id)]
        return templates.TemplateResponse(
            request,
            "video.html",
            {
                "video": video,
                "transcript": transcript,
                "versions": versions,
                "categories": database.list_categories(),
                "tags": database.list_tags(),
                "lang": language,
                "t": lambda key, **kwargs: tr(language, key, **kwargs),
            },
        )

    @app.post("/videos/{video_id}/edit")
    async def edit_video_transcript(video_id: int, text: str = Form(...)) -> RedirectResponse:
        library.save_edited_transcript(video_id, text)
        return RedirectResponse(url=f"/videos/{video_id}", status_code=303)

    @app.post("/videos/{video_id}/category")
    async def assign_video_category(video_id: int, category_name: str = Form("")) -> RedirectResponse:
        category_name = category_name.strip()
        category_id = None
        if category_name:
            category = database.create_category(category_name)
            category_id = int(category["id"])
        database.assign_category(video_id, category_id)
        return RedirectResponse(url=f"/videos/{video_id}", status_code=303)

    @app.post("/videos/{video_id}/tags")
    async def add_video_tag(video_id: int, tag_name: str = Form("")) -> RedirectResponse:
        tag_name = tag_name.strip()
        if tag_name:
            tag = database.create_tag(tag_name)
            database.add_video_tag(video_id, int(tag["id"]))
        return RedirectResponse(url=f"/videos/{video_id}", status_code=303)

    @app.post("/api/tasks/transcribe")
    async def create_transcription_task(payload: TranscribeTaskRequest) -> JSONResponse:
        try:
            source = payload.resolve_source()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        provider = (payload.provider or "").strip() or default_provider
        model = (payload.model or "").strip() or default_model
        task = task_service.submit_transcription(
            source=source,
            provider=provider,
            model=model,
            prompt=payload.prompt,
            source_meta=payload.monitor_meta() or None,
            cookie=payload.resolve_cookie(),
        )
        return JSONResponse({"task_id": task.id, "status": task.status})

    @app.post("/api/tasks/batch")
    async def create_batch_transcription_tasks(payload: BatchTranscribeTaskRequest) -> JSONResponse:
        source_chunks = list(payload.sources or [])
        if payload.source_text:
            source_chunks.append(payload.source_text)
        try:
            sources = parse_source_list("\n".join(source_chunks))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        tasks = _submit_transcription_tasks(
            task_service,
            sources=sources,
            provider=(payload.provider or "").strip() or default_provider,
            model=(payload.model or "").strip() or default_model,
            prompt=payload.prompt,
            cookie=payload.resolve_cookie(),
        )
        return JSONResponse(
            {
                "items": [asdict(task) for task in tasks],
                "count": len(tasks),
            }
        )

    @app.get("/api/tasks")
    async def list_tasks(
        status: str | None = Query(None),
        provider: str | None = Query(None),
    ) -> JSONResponse:
        return JSONResponse(
            {
                "items": [asdict(task) for task in task_service.list_tasks() if (status is None or task.status == status) and (provider is None or task.provider == provider)],
                "filters": {"status": status, "provider": provider},
            }
        )

    @app.get("/api/tasks/{task_id}")
    async def get_task(task_id: str) -> JSONResponse:
        task = task_service.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        return JSONResponse(asdict(task))

    @app.get("/api/tasks/{task_id}/progress")
    async def get_task_progress(task_id: str) -> JSONResponse:
        task = task_service.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        return JSONResponse(asdict(task))

    @app.get("/api/tasks/{task_id}/events")
    async def get_task_events(task_id: str) -> JSONResponse:
        task = task_service.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        return JSONResponse({"items": database.list_task_events(task_id)})

    @app.get("/api/videos")
    async def list_videos_api(
        query: str | None = Query(None),
        category_id: int | None = Query(None),
        tag_id: int | None = Query(None),
    ) -> JSONResponse:
        return JSONResponse(
            {
                "items": database.list_videos(query=query, category_id=category_id, tag_id=tag_id),
                "filters": {
                    "query": query,
                    "category_id": category_id,
                    "tag_id": tag_id,
                },
            }
        )

    @app.get("/api/videos/{video_id}")
    async def get_video_api(video_id: int) -> JSONResponse:
        video = database.get_video(video_id)
        if video is None:
            raise HTTPException(status_code=404, detail="video not found")
        return JSONResponse(video)

    @app.get("/api/videos/{video_id}/transcript")
    async def get_video_transcript(video_id: int, version_id: int | None = Query(None)) -> JSONResponse:
        if version_id is None:
            return JSONResponse(library.load_active_transcript(video_id))
        return JSONResponse(library.load_transcript_version(video_id, version_id))

    @app.get("/api/videos/{video_id}/metadata")
    async def get_video_metadata(video_id: int) -> JSONResponse:
        return JSONResponse(library.load_video_metadata(video_id))

    @app.put("/api/videos/{video_id}/transcript")
    async def update_video_transcript(video_id: int, payload: TranscriptUpdateRequest) -> JSONResponse:
        version_id = library.save_edited_transcript(video_id, payload.text)
        return JSONResponse({"video_id": video_id, "version_id": version_id})

    @app.get("/api/videos/{video_id}/versions")
    async def list_video_versions(video_id: int) -> JSONResponse:
        versions = [asdict(version) for version in database.list_transcript_versions(video_id)]
        return JSONResponse({"items": versions})

    @app.get("/api/videos/{video_id}/versions/{version_id}")
    async def get_video_version(video_id: int, version_id: int) -> JSONResponse:
        return JSONResponse(library.load_transcript_version(video_id, version_id))

    @app.post("/api/videos/{video_id}/versions/{version_id}/activate")
    async def activate_video_version(video_id: int, version_id: int) -> JSONResponse:
        database.activate_transcript_version(video_id, version_id)
        return JSONResponse({"video_id": video_id, "version_id": version_id})

    @app.get("/api/categories")
    async def list_categories_api() -> JSONResponse:
        return JSONResponse({"items": database.list_categories()})

    @app.post("/api/categories")
    async def create_category_api(payload: CategoryRequest) -> JSONResponse:
        if not payload.name:
            raise HTTPException(status_code=400, detail="name is required")
        category = database.create_category(payload.name)
        return JSONResponse(category)

    @app.put("/api/categories/{category_id}")
    async def update_category_api(category_id: int, payload: CategoryRequest) -> JSONResponse:
        if not payload.name:
            raise HTTPException(status_code=400, detail="name is required")
        category = database.update_category(category_id, payload.name)
        if category is None:
            raise HTTPException(status_code=404, detail="category not found")
        return JSONResponse(category)

    @app.delete("/api/categories/{category_id}")
    async def delete_category_api(category_id: int) -> JSONResponse:
        database.delete_category(category_id)
        return JSONResponse({"category_id": category_id})

    @app.post("/api/videos/{video_id}/category")
    async def assign_category_api(video_id: int, payload: CategoryRequest) -> JSONResponse:
        category_id = payload.category_id
        if category_id is None and payload.name:
            category = database.create_category(payload.name)
            category_id = int(category["id"])
        database.assign_category(video_id, category_id)
        return JSONResponse({"video_id": video_id, "category_id": category_id})

    @app.get("/api/tags")
    async def list_tags_api() -> JSONResponse:
        return JSONResponse({"items": database.list_tags()})

    @app.post("/api/tags")
    async def create_tag_api(payload: TagRequest) -> JSONResponse:
        if not payload.name:
            raise HTTPException(status_code=400, detail="name is required")
        tag = database.create_tag(payload.name)
        return JSONResponse(tag)

    @app.put("/api/tags/{tag_id}")
    async def update_tag_api(tag_id: int, payload: TagRequest) -> JSONResponse:
        if not payload.name:
            raise HTTPException(status_code=400, detail="name is required")
        tag = database.update_tag(tag_id, payload.name)
        if tag is None:
            raise HTTPException(status_code=404, detail="tag not found")
        return JSONResponse(tag)

    @app.delete("/api/tags/{tag_id}")
    async def delete_tag_api(tag_id: int) -> JSONResponse:
        database.delete_tag(tag_id)
        return JSONResponse({"tag_id": tag_id})

    @app.post("/api/videos/{video_id}/tags")
    async def add_video_tag_api(video_id: int, payload: TagRequest) -> JSONResponse:
        tag_id = payload.tag_id
        if tag_id is None and payload.name:
            tag = database.create_tag(payload.name)
            tag_id = int(tag["id"])
        if tag_id is None:
            raise HTTPException(status_code=400, detail="tag is required")
        database.add_video_tag(video_id, tag_id)
        return JSONResponse({"video_id": video_id, "tag_id": tag_id})

    @app.delete("/api/videos/{video_id}/tags/{tag_id}")
    async def remove_video_tag_api(video_id: int, tag_id: int) -> JSONResponse:
        database.remove_video_tag(video_id, tag_id)
        return JSONResponse({"video_id": video_id, "tag_id": tag_id})

    @app.get("/health")
    async def health() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    return app


def _normalize_cookie_text(raw: str | None) -> str | None:
    """规范化 biliCookie 字符串：去掉可选的 'Cookie:' 前缀，空串视为未传。"""
    text = (raw or "").strip()
    if text[:7].lower() == "cookie:":
        text = text[7:].strip()
    return text or None


def _submit_transcription_tasks(
    task_service: TaskService,
    *,
    sources: list[str],
    provider: str,
    model: str,
    prompt: str = "",
    cookie: str | None = None,
) -> list[TaskRecord]:
    return [
        task_service.submit_transcription(
            source=source,
            provider=provider,
            model=model,
            prompt=prompt,
            cookie=cookie,
        )
        for source in sources
    ]
