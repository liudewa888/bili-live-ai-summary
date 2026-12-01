from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import typer

from b2t import __version__
from b2t.binaries import find_ffmpeg
from b2t.bootstrap import ensure_bootstrap, run_bootstrap
from b2t.cli_progress import TqdmTaskRenderer
from b2t.cleanup import cleanup_media
from b2t.config import Settings
from b2t.database import AppDatabase
from b2t.factory import build_pipeline
from b2t.i18n import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES, dependency_sync_guidance, resolve_language, tr
from b2t.inputs import parse_source_list
from b2t.library import WorkspaceLibrary
from b2t.tasks import TaskService
from b2t.user_config import AppConfig


def create_app(language: str = DEFAULT_LANGUAGE) -> typer.Typer:
    app = typer.Typer(
        add_completion=False,
        no_args_is_help=True,
        help=tr(language, "app_help"),
    )

    @app.callback(invoke_without_command=True)
    def version_callback(
        version: bool = typer.Option(
            False,
            "--version",
            help=tr(language, "show_version"),
            is_eager=True,
        ),
    ) -> None:
        if version:
            typer.echo(__version__)
            raise typer.Exit()

    @app.command("transcribe", help=tr(language, "cmd_transcribe_help"))
    @app.command("tx", hidden=True)
    def transcribe(
        source: str = typer.Argument(..., help=tr(language, "arg_source_help")),
        provider: str | None = typer.Option(None, "--provider", help=tr(language, "opt_provider_help")),
        model: str | None = typer.Option(None, "--model", help=tr(language, "opt_model_help")),
        prompt: str = typer.Option("", "--prompt", help=tr(language, "opt_prompt_help")),
        output: Path | None = typer.Option(None, "--output", help=tr(language, "opt_output_help")),
        workspace: Path | None = typer.Option(None, "--workspace", help=tr(language, "opt_workspace_help")),
    ) -> None:
        """Download or open media, then transcribe it with the selected provider."""
        try:
            settings, config = _load_runtime(workspace=workspace, provider=provider, model=model)
            renderer = TqdmTaskRenderer(config.language)
            service = _build_task_service(
                settings=settings,
                config=config,
                provider=provider,
                model=model,
            )
            task = service.submit_transcription(
                source=source,
                provider=provider or config.default_provider,
                model=model or config.default_model,
                prompt=prompt,
                listener=renderer,
            )
            typer.echo(tr(config.language, "task_submitted", task_id=task.id))
            task = service.wait_for_task(task.id)
            if task.video_id is None:
                raise RuntimeError("transcription completed but no video record was created")
            video = service.database.get_video(task.video_id)
            if video is None:
                raise RuntimeError(f"video record not found: {task.video_id}")
            transcript = service.library.load_active_transcript(task.video_id)
        except Exception as exc:
            message = tr(_detect_preferred_language(workspace), "error_prefix", message=exc)
            typer.secho(message, err=True, fg=typer.colors.RED)
            raise typer.Exit(code=1) from exc

        typer.echo(tr(config.language, "transcript_saved", path=transcript["file_path"]))
        typer.echo(tr(config.language, "metadata_saved", path=video["metadata_path"]))
        _report_insight_outcome(video["metadata_path"], config.language)

    @app.command("insight", help=tr(language, "cmd_insight_help"))
    def insight(
        transcript: Path = typer.Argument(..., help=tr(language, "arg_source_help")),
        debug: bool = typer.Option(False, "--debug", "-d", help=tr(language, "opt_debug_help")),
        model: str = typer.Option(
            "",
            "--model",
            "-m",
            help=tr(language, "opt_model_help"),
        ),
        workspace: Path | None = typer.Option(None, "--workspace", help=tr(language, "opt_workspace_help")),
    ) -> None:
        """Run the AI insight pipeline on an existing transcript file."""
        selected_language = _detect_preferred_language(workspace)
        from b2t.insight import run_insight

        settings = Settings.from_workspace(workspace)
        config = AppConfig.load(settings)
        try:
            result = run_insight(
                transcript,
                cfg=config.insight,
                settings=settings,
                debug=debug,
                model_alias=model.strip() or None,
            )
        except Exception as exc:
            typer.secho(
                tr(selected_language, "error_prefix", message=exc),
                err=True,
                fg=typer.colors.RED,
            )
            raise typer.Exit(code=1) from exc
        if result.model:
            typer.echo(tr(selected_language, "insight_model_line", model=result.model))
        typer.secho(tr(selected_language, "insight_result_line", insight=result.insight_path), fg=typer.colors.GREEN)
        typer.echo(tr(selected_language, "insight_poster_line", mode=result.poster_mode, poster=result.poster_path))
        if debug:
            typer.echo(tr(selected_language, "insight_debug_saved", dir=settings.debug_dir))
            typer.echo(tr(selected_language, "insight_debug_dingtalk_skipped"))
            if result.image_url:
                typer.echo(tr(selected_language, "insight_debug_image_link", url=result.image_url))
        else:
            status_key = "insight_pushed" if result.pushed_dingtalk else "insight_not_pushed"
            typer.echo(tr(selected_language, status_key))

    @app.command("models", help=tr(language, "cmd_models_help"))
    def models(
        workspace: Path | None = typer.Option(None, "--workspace", help=tr(language, "opt_workspace_help")),
    ) -> None:
        """List configured LLM models and mark the active one."""
        selected_language = _detect_preferred_language(workspace)
        settings = Settings.from_workspace(workspace)
        cfg = AppConfig.load(settings).insight
        profiles = cfg.profiles()
        if not profiles:
            typer.echo(tr(selected_language, "models_empty"))
            raise typer.Exit(code=1)

        active = (cfg.active_model or "").strip().lower()
        typer.echo(tr(selected_language, "models_header"))
        for alias, profile in profiles.items():
            mark = "●" if alias == active else " "
            state = tr(selected_language, "models_ready" if profile.ready else "models_not_ready")
            typer.echo(f"{mark} {alias:<12} {profile.model:<28} {state}")

        if active and active in profiles:
            typer.secho(
                tr(selected_language, "models_active_line", alias=active, model=profiles[active].model),
                fg=typer.colors.GREEN,
            )
        else:
            typer.secho(tr(selected_language, "models_none_active"), fg=typer.colors.YELLOW)

    @app.command("switch", help=tr(language, "cmd_switch_help"))
    def switch(
        alias: str = typer.Argument(..., help=tr(language, "arg_alias_help")),
        workspace: Path | None = typer.Option(None, "--workspace", help=tr(language, "opt_workspace_help")),
    ) -> None:
        """Switch the active model (only one is used per run)."""
        selected_language = _detect_preferred_language(workspace)
        settings = Settings.from_workspace(workspace)
        config = AppConfig.load(settings)
        profiles = config.insight.profiles()
        wanted = alias.strip().lower()
        if wanted not in profiles:
            available = "、".join(profiles) or "（无）"
            typer.secho(
                tr(selected_language, "switch_unknown", alias=alias, available=available),
                err=True,
                fg=typer.colors.RED,
            )
            raise typer.Exit(code=1)

        profile = profiles[wanted]
        missing = profile.missing_fields()
        if missing:
            typer.secho(
                tr(selected_language, "switch_not_ready", alias=wanted, fields="、".join(missing)),
                err=True,
                fg=typer.colors.RED,
            )
            raise typer.Exit(code=1)

        # 只写 active_model：一次只用一个，不需要额外的开关字段
        config.insight.active_model = wanted
        config.save(settings)
        typer.secho(
            tr(selected_language, "switch_done", alias=wanted, model=profile.model),
            fg=typer.colors.GREEN,
        )

    def _report_insight_outcome(metadata_path: str, language: str) -> None:
        """转写命令结束后，把洞察结果或失败原因打印出来。"""
        try:
            metadata = json.loads(Path(metadata_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        insight_info = metadata.get("insight")
        if insight_info:
            typer.secho(
                tr(language, "insight_result_line", insight=insight_info.get("insight_path", "")),
                fg=typer.colors.GREEN,
            )
            typer.echo(
                tr(
                    language,
                    "insight_poster_line",
                    mode=insight_info.get("poster_mode", "local"),
                    poster=insight_info.get("poster_path", ""),
                )
            )
            status_key = "insight_pushed" if insight_info.get("pushed_dingtalk") else "insight_not_pushed"
            typer.echo(tr(language, status_key))
            return
        error = metadata.get("insight_error")
        if error:
            typer.secho(
                tr(language, "insight_failed_warning", message=error),
                fg=typer.colors.YELLOW,
            )

    @app.command("batch", help=tr(language, "cmd_batch_help"))
    def batch_transcribe(
        sources: list[str] | None = typer.Argument(None, help=tr(language, "arg_sources_help")),
        source_file: Path | None = typer.Option(None, "--file", "-f", help=tr(language, "opt_source_file_help")),
        provider: str | None = typer.Option(None, "--provider", help=tr(language, "opt_provider_help")),
        model: str | None = typer.Option(None, "--model", help=tr(language, "opt_model_help")),
        prompt: str = typer.Option("", "--prompt", help=tr(language, "opt_prompt_help")),
        workspace: Path | None = typer.Option(None, "--workspace", help=tr(language, "opt_workspace_help")),
    ) -> None:
        """Submit multiple transcription tasks from arguments or a newline-separated file."""
        selected_language = _detect_preferred_language(workspace)
        try:
            settings, config = _load_runtime(workspace=workspace, provider=provider, model=model)
            service = _build_task_service(
                settings=settings,
                config=config,
                provider=provider,
                model=model,
            )
            source_values = _collect_batch_sources(sources or [], source_file)
            tasks = [
                service.submit_transcription(
                    source=source,
                    provider=provider or config.default_provider,
                    model=model or config.default_model,
                    prompt=prompt,
                )
                for source in source_values
            ]
            typer.echo(tr(config.language, "batch_submitted", count=len(tasks)))
            for task in tasks:
                typer.echo(f"{task.id}\t{task.source_input}")

            failed = 0
            for task in tasks:
                try:
                    completed = service.wait_for_task(task.id)
                except Exception as exc:
                    failed += 1
                    typer.secho(
                        tr(config.language, "batch_task_failed", task_id=task.id, message=exc),
                        err=True,
                        fg=typer.colors.RED,
                    )
                    continue
                if completed.status == "completed":
                    typer.echo(tr(config.language, "batch_task_completed", task_id=completed.id))
                else:
                    failed += 1
                    typer.secho(
                        tr(config.language, "batch_task_failed", task_id=completed.id, message=completed.error_message),
                        err=True,
                        fg=typer.colors.RED,
                    )
        except Exception as exc:
            message = tr(selected_language, "error_prefix", message=exc)
            typer.secho(message, err=True, fg=typer.colors.RED)
            raise typer.Exit(code=1) from exc

        if failed:
            raise typer.Exit(code=1)

    @app.command("doctor", help=tr(language, "cmd_doctor_help"))
    @app.command("diag", hidden=True)
    def doctor(
        workspace: Path | None = typer.Option(None, "--workspace", help=tr(language, "opt_workspace_help")),
    ) -> None:
        """Print the current runtime requirements and what is missing."""
        selected_language = _detect_preferred_language(workspace)
        ffmpeg = find_ffmpeg()
        rows: list[tuple[str, str]] = [(tr(selected_language, "doctor_ffmpeg"), ffmpeg or tr(selected_language, "status_missing"))]

        try:
            import yt_dlp  # noqa: F401
        except ImportError:
            rows.insert(0, (tr(selected_language, "doctor_yt_dlp"), tr(selected_language, "status_missing")))
        else:
            rows.insert(0, (tr(selected_language, "doctor_yt_dlp"), tr(selected_language, "status_ok")))

        try:
            import whisper  # noqa: F401
        except ImportError:
            rows.append((tr(selected_language, "doctor_whisper"), tr(selected_language, "status_missing")))
        else:
            rows.append((tr(selected_language, "doctor_whisper"), tr(selected_language, "status_ok")))

        try:
            import funasr_onnx  # noqa: F401
        except ImportError:
            rows.append((tr(selected_language, "doctor_sensevoice"), tr(selected_language, "status_missing")))
        else:
            rows.append((tr(selected_language, "doctor_sensevoice"), tr(selected_language, "status_ok")))

        try:
            import requests  # noqa: F401
        except ImportError:
            rows.append((tr(selected_language, "doctor_requests"), tr(selected_language, "status_missing")))
        else:
            rows.append((tr(selected_language, "doctor_requests"), tr(selected_language, "status_ok")))

        for label, status in rows:
            typer.echo(f"{label}: {status}")

    @app.command("probe", help=tr(language, "cmd_probe_help"))
    def probe(
        workspace: Path | None = typer.Option(None, "--workspace", help=tr(language, "opt_workspace_help")),
    ) -> None:
        """Probe which Volcengine speech resources the configured key can use."""
        selected_language = _detect_preferred_language(workspace)
        settings = Settings.from_workspace(workspace)
        config = AppConfig.load(settings)
        api_key = os.getenv("B2T_VOLC_API_KEY") or config.volcengine.api_key
        app_key = os.getenv("B2T_VOLC_APP_KEY") or config.volcengine.app_key
        access_key = os.getenv("B2T_VOLC_ACCESS_KEY") or config.volcengine.access_key

        if not api_key and not (app_key and access_key):
            typer.secho(tr(selected_language, "probe_no_key"), err=True, fg=typer.colors.RED)
            raise typer.Exit(code=1)

        typer.echo(tr(selected_language, "probe_checking"))
        from b2t.transcribers.volcengine import probe_resources

        try:
            rows = probe_resources(
                api_key=api_key,
                app_key=app_key,
                access_key=access_key,
            )
        except Exception as exc:
            typer.secho(
                tr(selected_language, "error_prefix", message=exc),
                err=True,
                fg=typer.colors.RED,
            )
            raise typer.Exit(code=1) from exc

        labels = {
            "granted": tr(selected_language, "probe_granted"),
            "denied": tr(selected_language, "probe_denied"),
            "error": tr(selected_language, "probe_error"),
        }
        for row in rows:
            status = labels.get(row["status"], labels["error"])
            color = typer.colors.GREEN if row["status"] == "granted" else typer.colors.WHITE
            typer.secho(f"{status}\t{row['resource_id']:<28}{row['label']}", fg=color)

        granted = [row["resource_id"] for row in rows if row["status"] == "granted"]
        current = config.volcengine.resource_id
        current_status = labels["granted"] if current in granted else labels["denied"]
        typer.echo()
        typer.echo(tr(selected_language, "probe_current", resource_id=current, status=current_status))
        typer.echo(tr(selected_language, "probe_hint") if granted else tr(selected_language, "probe_none_granted"))

        if dropped := [row for row in rows if row["status"] == "error" and row["message"]]:
            typer.echo()
            for row in dropped:
                typer.secho(
                    f"{row['resource_id']}: [{row['code'] or '?'}] {row['message']}",
                    fg=typer.colors.YELLOW,
                )

    @app.command("bootstrap", help=tr(language, "cmd_bootstrap_help"))
    @app.command("init", hidden=True)
    def bootstrap(
        workspace: Path | None = typer.Option(None, "--workspace", help=tr(language, "opt_workspace_help")),
        sync_only: bool = typer.Option(False, "--sync-only", help=tr(language, "bootstrap_sync_only")),
    ) -> None:
        """Create or update the local bili-live-ai-summary config."""
        settings = Settings.from_workspace(workspace)
        if sync_only and not settings.config_path.exists():
            typer.secho(tr(_detect_preferred_language(workspace), "bootstrap_sync_only_missing_config"), err=True, fg=typer.colors.RED)
            raise typer.Exit(code=1)
        run_bootstrap(settings=settings, interactive=not sync_only)

    @app.command("web", help=tr(language, "cmd_web_help"))
    @app.command("ui", hidden=True)
    def web_ui(
        host: str = typer.Option("127.0.0.1", "--host", help=tr(language, "opt_host_help")),
        port: int = typer.Option(8000, "--port", help=tr(language, "opt_port_help")),
        provider: str | None = typer.Option(None, "--provider", help=tr(language, "opt_provider_help")),
        model: str | None = typer.Option(None, "--model", help=tr(language, "opt_model_help")),
        workspace: Path | None = typer.Option(None, "--workspace", help=tr(language, "opt_workspace_help")),
    ) -> None:
        """Launch the plain HTML web interface."""
        _run_server(host=host, port=port, provider=provider, model=model, workspace=workspace)

    @app.command("server", help=tr(language, "cmd_server_help"))
    @app.command("srv", hidden=True)
    def server_mode(
        host: str = typer.Option("0.0.0.0", "--host", help=tr(language, "opt_host_help")),
        port: int = typer.Option(8000, "--port", help=tr(language, "opt_port_help")),
        provider: str | None = typer.Option(None, "--provider", help=tr(language, "opt_provider_help")),
        model: str | None = typer.Option(None, "--model", help=tr(language, "opt_model_help")),
        workspace: Path | None = typer.Option(None, "--workspace", help=tr(language, "opt_workspace_help")),
    ) -> None:
        """Launch the server feature for Docker or LAN deployment."""
        _run_server(host=host, port=port, provider=provider, model=model, workspace=workspace)

    @app.command("window", help=tr(language, "cmd_window_help"))
    @app.command("win", hidden=True)
    def window_mode(
        provider: str | None = typer.Option(None, "--provider", help=tr(language, "opt_provider_help")),
        model: str | None = typer.Option(None, "--model", help=tr(language, "opt_model_help")),
        workspace: Path | None = typer.Option(None, "--workspace", help=tr(language, "opt_workspace_help")),
    ) -> None:
        """Launch the Tk window feature."""
        from b2t.window_app import run_window

        settings, config = _load_runtime(workspace=workspace, provider=provider, model=model)

        run_window(
            pipeline_factory=lambda selected_provider, selected_model, selected_workspace: build_pipeline(
                settings=Settings.from_workspace(selected_workspace or settings.workspace_root),
                config=config,
                provider=selected_provider or provider or config.default_provider,
                model=selected_model or model or config.default_model,
            ),
            default_provider=provider or config.default_provider,
            default_model=model or config.default_model,
            default_workspace=settings.workspace_root,
            language=config.language,
        )

    @app.command("language", help=tr(language, "cmd_language_help"))
    @app.command("lang", hidden=True)
    def language_command(
        value: str = typer.Argument(..., help=tr(language, "opt_language_help")),
        workspace: Path | None = typer.Option(None, "--workspace", help=tr(language, "opt_workspace_help")),
    ) -> None:
        """Switch the preferred interface language."""
        resolved = resolve_language(value)
        if not resolved:
            typer.secho(tr(language, "unsupported_language", language=value), err=True, fg=typer.colors.RED)
            raise typer.Exit(code=1)

        settings = Settings.from_workspace(workspace)
        config = AppConfig.load(settings)
        config.language = resolved
        config.save(settings)
        typer.echo(tr(resolved, "language_updated", language=SUPPORTED_LANGUAGES[resolved]))

    return app


def main() -> None:
    create_app(_detect_preferred_language())(prog_name="bili-live-ai-summary")


def _load_runtime(
    *,
    workspace: Path | None,
    provider: str | None = None,
    model: str | None = None,
    allow_bootstrap: bool = True,
) -> tuple[Settings, AppConfig]:
    settings = Settings.from_workspace(workspace)
    config = ensure_bootstrap(
        settings=settings,
        allow_prompt=allow_bootstrap and sys.stdin.isatty(),
    )
    if provider:
        config.default_provider = provider
    if model:
        config.default_model = model
    return settings, config


def _run_server(*, host: str, port: int, provider: str | None, model: str | None, workspace: Path | None) -> None:
    selected_language = _detect_preferred_language(workspace)
    try:
        import uvicorn
    except ImportError as exc:
        typer.secho(
            tr(
                selected_language,
                "missing_dependency",
                name="web/server",
                guidance=dependency_sync_guidance(selected_language),
            ),
            err=True,
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=1) from exc

    from b2t.web import _is_full_ui_mode, create_app

    settings, config = _load_runtime(workspace=workspace, provider=provider, model=model)
    service = _build_task_service(settings=settings, config=config, provider=provider, model=model)
    # 启动即清理过期的中间产物（downloads/audio），保留天数见 config.json 的 media_retention_days
    removed = cleanup_media(settings, config.media_retention_days)
    if removed:
        typer.echo(tr(config.language, "media_cleanup_done", count=len(removed)))
    if not _is_full_ui_mode():
        typer.echo(tr(_detect_preferred_language(workspace), "api_only_notice"))
    app_instance = create_app(
        task_service=service,
        library=service.library,
        database=service.database,
        default_provider=provider or config.default_provider,
        default_model=model or config.default_model,
        language=config.language,
    )
    uvicorn.run(app_instance, host=host, port=port)


def _detect_preferred_language(workspace: Path | None = None) -> str:
    env_language = resolve_language(os.getenv("B2T_LANG"))
    if env_language:
        return env_language

    settings = Settings.from_workspace(workspace)
    if settings.config_path.exists():
        return AppConfig.load(settings).language
    return DEFAULT_LANGUAGE


def _build_task_service(
    *,
    settings: Settings,
    config: AppConfig,
    provider: str | None = None,
    model: str | None = None,
) -> TaskService:
    database = AppDatabase(settings)
    library = WorkspaceLibrary(settings, database)
    service = TaskService(
        database=database,
        library=library,
        pipeline_factory=lambda selected_provider, selected_model: build_pipeline(
            settings=settings,
            config=config,
            provider=selected_provider or provider or config.default_provider,
            model=selected_model or model or config.default_model,
        ),
    )
    service.ensure_indexed()
    return service


def _collect_batch_sources(sources: list[str], source_file: Path | None) -> list[str]:
    chunks: list[str] = []
    if source_file is not None:
        chunks.append(source_file.expanduser().read_text(encoding="utf-8"))
    chunks.extend(sources)
    return parse_source_list("\n".join(chunks))


app = create_app(DEFAULT_LANGUAGE)
