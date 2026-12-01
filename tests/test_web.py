import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

from b2t.config import Settings
from b2t.database import AppDatabase
from b2t.library import WorkspaceLibrary
from b2t.models import SourceRef, TranscriptResult
from b2t.tasks import TaskService
from b2t.web import create_app


class FakePipeline:
    def __init__(self, settings: Settings, provider: str, model: str) -> None:
        self.settings = settings
        self.provider = provider
        self.model = model
        self.last_source_meta: dict[str, str] | None = None
        self.last_cookie: str | None = None

    def transcribe(
        self,
        source: str,
        *,
        prompt: str | None = None,
        output: Path | None = None,
        progress=None,
        source_meta: dict[str, str] | None = None,
        cookie: str | None = None,
    ) -> TranscriptResult:
        self.last_source_meta = source_meta
        self.last_cookie = cookie
        source_id = hashlib.sha1(source.encode("utf-8")).hexdigest()[:12]
        transcript_path = self.settings.transcripts_original_dir / f"demo-{source_id}.txt"
        metadata_path = self.settings.metadata_dir / f"demo-{source_id}.json"
        transcript_path.write_text("demo text\n", encoding="utf-8")
        metadata_path.write_text("{}", encoding="utf-8")
        if progress is not None:
            progress.running("transcribing", message="transcribing", stage_progress=1.0)
        return TranscriptResult(
            source=SourceRef(raw_input=source, kind="bilibili", display_name="demo", url=source, bv="BV1xx411c7XD"),
            engine=self.provider,
            model=self.model,
            text="demo text",
            audio_path=self.settings.audio_dir / "demo.wav",
            transcript_path=transcript_path,
            metadata_path=metadata_path,
            video_path=self.settings.downloads_dir / "demo.mp4",
            metadata={"language": "zh", "download": {"title": "Demo Title"}},
        )


def build_test_app(tmp_path: Path, *, full_ui: bool | None = True):
    settings = Settings.from_workspace(tmp_path / ".b2t")
    database = AppDatabase(settings)
    library = WorkspaceLibrary(settings, database)
    service = TaskService(
        database=database,
        library=library,
        pipeline_factory=lambda provider, model: FakePipeline(settings, provider, model),
    )
    app = create_app(
        task_service=service,
        library=library,
        database=database,
        default_provider="sensevoice",
        default_model="base",
        language="zh-CN",
        full_ui=full_ui,
    )
    return app, service, database, library


def test_index_page_renders_form_and_video_list(tmp_path: Path) -> None:
    app, _, _, _ = build_test_app(tmp_path)
    client = TestClient(app)

    response = client.get("/")
    assert response.status_code == 200
    assert "Bilibili 视频转文字" in response.text
    assert 'value="sensevoice"' in response.text
    assert "Videos" in response.text


def test_api_transcribe_returns_task_and_video_can_be_edited(tmp_path: Path) -> None:
    app, service, database, library = build_test_app(tmp_path)
    client = TestClient(app)

    response = client.post(
        "/api/tasks/transcribe",
        json={
            "source": "https://www.bilibili.com/video/BV1xx411c7XD",
            "provider": "sensevoice",
            "model": "tiny",
            "prompt": "",
        },
    )
    assert response.status_code == 200
    task_id = response.json()["task_id"]

    task = service.wait_for_task(task_id)
    assert task.video_id is not None

    video_response = client.get("/api/videos")
    assert video_response.status_code == 200
    assert len(video_response.json()["items"]) == 1

    transcript_response = client.get(f"/api/videos/{task.video_id}/transcript")
    assert transcript_response.status_code == 200
    assert transcript_response.json()["text"] == "demo text\n"

    update_response = client.put(
        f"/api/videos/{task.video_id}/transcript",
        json={"text": "edited text"},
    )
    assert update_response.status_code == 200

    transcript_after = client.get(f"/api/videos/{task.video_id}/transcript")
    assert transcript_after.json()["text"] == "edited text\n"


def test_api_batch_transcribe_returns_multiple_tasks(tmp_path: Path) -> None:
    app, service, _, _ = build_test_app(tmp_path)
    client = TestClient(app)

    response = client.post(
        "/api/tasks/batch",
        json={
            "source_text": "\n".join(
                [
                    "https://www.bilibili.com/video/BV1xx411c7XD",
                    "BV1yy411c7XD",
                ]
            ),
            "provider": "sensevoice",
            "model": "tiny",
            "prompt": "",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 2
    assert len(payload["items"]) == 2

    for item in payload["items"]:
        task = service.wait_for_task(item["id"])
        assert task.status == "completed"


def test_form_batch_transcribe_renders_batch_page(tmp_path: Path) -> None:
    app, service, _, _ = build_test_app(tmp_path)
    client = TestClient(app)

    response = client.post(
        "/transcribe",
        data={
            "source": "BV1xx411c7XD\nBV1yy411c7XD",
            "provider": "whisper",
            "model": "small",
            "prompt": "",
        },
    )

    assert response.status_code == 200
    assert "已提交 2 个任务" in response.text
    assert "BV1xx411c7XD" in response.text
    assert "BV1yy411c7XD" in response.text
    for task in service.list_tasks():
        service.wait_for_task(task.id)


def test_api_supports_categories_tags_and_versions(tmp_path: Path) -> None:
    app, service, _, _ = build_test_app(tmp_path)
    client = TestClient(app)

    task_id = client.post(
        "/api/tasks/transcribe",
        json={
            "source": "https://www.bilibili.com/video/BV1xx411c7XD",
            "provider": "whisper",
            "model": "small",
            "prompt": "",
        },
    ).json()["task_id"]
    task = service.wait_for_task(task_id)
    assert task.video_id is not None

    category = client.post("/api/categories", json={"name": "Research"}).json()
    assert category["name"] == "Research"
    tag = client.post("/api/tags", json={"name": "important"}).json()
    assert tag["name"] == "important"

    assign_category = client.post(
        f"/api/videos/{task.video_id}/category",
        json={"category_id": category["id"]},
    )
    assert assign_category.status_code == 200

    assign_tag = client.post(
        f"/api/videos/{task.video_id}/tags",
        json={"tag_id": tag["id"]},
    )
    assert assign_tag.status_code == 200

    versions = client.get(f"/api/videos/{task.video_id}/versions").json()["items"]
    assert len(versions) == 1

    client.put(f"/api/videos/{task.video_id}/transcript", json={"text": "second version"})
    versions = client.get(f"/api/videos/{task.video_id}/versions").json()["items"]
    assert len(versions) == 2

    activate = client.post(f"/api/videos/{task.video_id}/versions/{versions[-1]['id']}/activate")
    assert activate.status_code == 200


def test_api_exposes_task_events_and_filtered_video_queries(tmp_path: Path) -> None:
    app, service, _, _ = build_test_app(tmp_path)
    client = TestClient(app)

    task_id = client.post(
        "/api/tasks/transcribe",
        json={
            "source": "https://www.bilibili.com/video/BV1xx411c7XD",
            "provider": "whisper",
            "model": "small",
            "prompt": "",
        },
    ).json()["task_id"]
    task = service.wait_for_task(task_id)
    assert task.video_id is not None

    events = client.get(f"/api/tasks/{task_id}/events")
    assert events.status_code == 200
    assert len(events.json()["items"]) >= 2
    assert events.json()["items"][0]["task_id"] == task_id

    category = client.post("/api/categories", json={"name": "Research"}).json()
    tag = client.post("/api/tags", json={"name": "important"}).json()
    client.post(f"/api/videos/{task.video_id}/category", json={"category_id": category["id"]})
    client.post(f"/api/videos/{task.video_id}/tags", json={"tag_id": tag["id"]})

    filtered = client.get(f"/api/videos?query=demo&category_id={category['id']}&tag_id={tag['id']}")
    assert filtered.status_code == 200
    assert len(filtered.json()["items"]) == 1
    assert filtered.json()["items"][0]["id"] == task.video_id


def test_api_supports_category_tag_crud_and_version_detail(tmp_path: Path) -> None:
    app, service, _, _ = build_test_app(tmp_path)
    client = TestClient(app)

    task_id = client.post(
        "/api/tasks/transcribe",
        json={
            "source": "https://www.bilibili.com/video/BV1xx411c7XD",
            "provider": "whisper",
            "model": "small",
            "prompt": "",
        },
    ).json()["task_id"]
    task = service.wait_for_task(task_id)
    assert task.video_id is not None

    category = client.post("/api/categories", json={"name": "Research"}).json()
    updated_category = client.put(f"/api/categories/{category['id']}", json={"name": "Archive"}).json()
    assert updated_category["name"] == "Archive"

    tag = client.post("/api/tags", json={"name": "important"}).json()
    updated_tag = client.put(f"/api/tags/{tag['id']}", json={"name": "featured"}).json()
    assert updated_tag["name"] == "featured"

    client.put(f"/api/videos/{task.video_id}/transcript", json={"text": "edited once"})
    versions = client.get(f"/api/videos/{task.video_id}/versions").json()["items"]
    version_detail = client.get(f"/api/videos/{task.video_id}/versions/{versions[0]['id']}")
    assert version_detail.status_code == 200
    assert "text" in version_detail.json()

    delete_tag = client.delete(f"/api/tags/{updated_tag['id']}")
    assert delete_tag.status_code == 200
    delete_category = client.delete(f"/api/categories/{updated_category['id']}")
    assert delete_category.status_code == 200


def test_api_exposes_task_filters_and_video_metadata(tmp_path: Path) -> None:
    app, service, _, _ = build_test_app(tmp_path)
    client = TestClient(app)

    task_id = client.post(
        "/api/tasks/transcribe",
        json={
            "source": "https://www.bilibili.com/video/BV1xx411c7XD",
            "provider": "sensevoice",
            "model": "tiny",
            "prompt": "",
        },
    ).json()["task_id"]
    task = service.wait_for_task(task_id)
    assert task.video_id is not None

    filtered_tasks = client.get("/api/tasks?status=completed&provider=sensevoice")
    assert filtered_tasks.status_code == 200
    assert len(filtered_tasks.json()["items"]) == 1

    metadata = client.get(f"/api/videos/{task.video_id}/metadata")
    assert metadata.status_code == 200
    assert metadata.json()["engine"] == "sensevoice"


def test_api_transcribe_accepts_monitor_payload(tmp_path: Path) -> None:
    """监控程序直接 POST {link,title,time,upName,mid} 即可创建任务。"""
    settings = Settings.from_workspace(tmp_path / ".b2t")
    database = AppDatabase(settings)
    library = WorkspaceLibrary(settings, database)
    created: list[FakePipeline] = []

    def factory(provider: str, model: str) -> FakePipeline:
        pipeline = FakePipeline(settings, provider, model)
        created.append(pipeline)
        return pipeline

    service = TaskService(database=database, library=library, pipeline_factory=factory)
    app = create_app(
        task_service=service,
        library=library,
        database=database,
        default_provider="sensevoice",
        default_model="base",
        language="zh-CN",
    )
    client = TestClient(app)

    response = client.post(
        "/api/tasks/transcribe",
        json={
            "link": "https://www.bilibili.com/video/BV1hLxu65Eci/?spm_id_from=333.1387.0.0",
            "title": "【直播回放】聊聊天 2026年10月27日22点场",
            "time": "2026-10-27",
            "upName": "笨笨的韭菜",
            "mid": "517323457",
        },
    )
    assert response.status_code == 200
    task_id = response.json()["task_id"]
    service.wait_for_task(task_id)

    assert created, "pipeline 未被创建"
    assert created[0].last_source_meta == {
        "link": "https://www.bilibili.com/video/BV1hLxu65Eci/?spm_id_from=333.1387.0.0",
        "title": "【直播回放】聊聊天 2026年10月27日22点场",
        "publish_time": "2026-10-27",
        "uploader": "笨笨的韭菜",
        "mid": "517323457",
    }
    # 未传 provider/model 时应落到服务端默认（config.json 的 default_*），
    # 而不是退化成 whisper/small 导致「下载完就失败」。
    task = service.get_task(task_id)
    assert task is not None
    assert (task.provider, task.model) == ("sensevoice", "base")


def test_api_transcribe_derives_publish_time_from_title(tmp_path: Path) -> None:
    """监控程序不传 time 也能工作：从标题最后一段解析发布时刻，bvid 一并透传。"""
    settings = Settings.from_workspace(tmp_path / ".b2t")
    database = AppDatabase(settings)
    library = WorkspaceLibrary(settings, database)
    created: list[FakePipeline] = []

    def factory(provider: str, model: str) -> FakePipeline:
        pipeline = FakePipeline(settings, provider, model)
        created.append(pipeline)
        return pipeline

    service = TaskService(database=database, library=library, pipeline_factory=factory)
    app = create_app(
        task_service=service,
        library=library,
        database=database,
        default_provider="volcengine",
        default_model="bigmodel",
        language="zh-CN",
    )
    client = TestClient(app)

    response = client.post(
        "/api/tasks/transcribe",
        json={
            "link": "https://www.bilibili.com/video/BV1hLxu65Eci",
            "title": "【直播回放】聊聊天 2026年10月27日22点场",
            "upName": "笨笨的韭菜",
            "mid": "517323457",
            "bvid": "BV1hLxu65Eci",
        },
    )
    assert response.status_code == 200
    service.wait_for_task(response.json()["task_id"])

    meta = created[0].last_source_meta
    assert meta["publish_time"] == "2026-10-27T22:00:00"
    assert meta["bvid"] == "BV1hLxu65Eci"


def test_api_transcribe_rejects_missing_source_and_link(tmp_path: Path) -> None:
    app, _, _, _ = build_test_app(tmp_path)
    client = TestClient(app)

    response = client.post("/api/tasks/transcribe", json={"title": "只有标题"})
    assert response.status_code == 400
    assert "source/link" in response.json()["detail"]


def test_minimal_mode_is_default_and_web_ui_needs_opt_in(tmp_path: Path) -> None:
    """默认最小 API：只保留 /health + 任务提交/查询；完整 UI 需显式开启。"""
    app, service, _, _ = build_test_app(tmp_path, full_ui=False)
    client = TestClient(app)

    # Web UI 与管理接口对外不可见
    assert client.get("/").status_code == 404
    assert client.get("/videos/1").status_code == 404
    assert client.get("/api/videos").status_code == 404
    assert client.get("/api/categories").status_code == 404
    # 非 GET/POST 方法一律 405
    assert client.delete("/api/categories/1").status_code == 405
    assert client.put("/api/videos/1/transcript", json={"text": "x"}).status_code == 405

    # 白名单内的照常工作
    assert client.get("/health").json() == {"status": "ok"}
    source = "https://www.bilibili.com/video/BV1xx411c7XD"
    response = client.post("/api/tasks/transcribe", json={"source": source})
    assert response.status_code == 200
    task_id = response.json()["task_id"]
    service.wait_for_task(task_id)

    assert client.get("/api/tasks").status_code == 200
    detail = client.get(f"/api/tasks/{task_id}")
    assert detail.status_code == 200
    assert detail.json()["status"] == "completed"


def test_full_ui_enabled_by_env(tmp_path: Path, monkeypatch) -> None:
    """不传 override 时由 B2T_WEB_UI 决定：默认 404，=1 则 UI 可用。"""
    monkeypatch.delenv("B2T_WEB_UI", raising=False)
    app, _, _, _ = build_test_app(tmp_path, full_ui=None)
    assert TestClient(app).get("/").status_code == 404

    monkeypatch.setenv("B2T_WEB_UI", "1")
    app2, _, _, _ = build_test_app(tmp_path / "b", full_ui=None)
    assert TestClient(app2).get("/").status_code == 200



def test_api_transcribe_passes_bili_cookie_and_keeps_it_out_of_metadata(tmp_path: Path) -> None:
    """充电视频：biliCookie 透传给 pipeline 只用于下载，不写进监控元数据 / metadata。"""
    settings = Settings.from_workspace(tmp_path / ".b2t")
    database = AppDatabase(settings)
    library = WorkspaceLibrary(settings, database)
    created: list[FakePipeline] = []

    def factory(provider: str, model: str) -> FakePipeline:
        pipeline = FakePipeline(settings, provider, model)
        created.append(pipeline)
        return pipeline

    service = TaskService(database=database, library=library, pipeline_factory=factory)
    app = create_app(
        task_service=service,
        library=library,
        database=database,
        default_provider="volcengine",
        default_model="bigmodel",
        language="zh-CN",
    )
    client = TestClient(app)

    response = client.post(
        "/api/tasks/transcribe",
        json={
            "link": "https://www.bilibili.com/video/BV1hLxu65Eci",
            "title": "【直播回放】聊聊天 2026年10月27日22点场",
            "upName": "笨笨的韭菜",
            "mid": "517323457",
            "bvid": "BV1hLxu65Eci",
            "biliCookie": "SESSDATA=abc123; bili_jct=def456",
        },
    )
    assert response.status_code == 200
    service.wait_for_task(response.json()["task_id"])

    assert created and created[0].last_cookie == "SESSDATA=abc123; bili_jct=def456"
    meta = created[0].last_source_meta or {}
    assert "biliCookie" not in meta and "bili_cookie" not in meta
    assert all("SESSDATA" not in str(value) for value in meta.values())
