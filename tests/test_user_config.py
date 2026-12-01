from pathlib import Path

from b2t.config import Settings
from b2t.user_config import AppConfig


def test_app_config_round_trip(tmp_path: Path) -> None:
    settings = Settings.from_workspace(tmp_path / ".b2t")
    config = AppConfig(
        default_provider="sensevoice",
        default_model="C:/models/sensevoice-small",
        language="en-US",
    )
    config.enabled_features = ["web", "window"]
    config.sensevoice.model_dir = "C:/models/sensevoice-small"
    config.volcengine.api_key = "secret"
    config.save(settings)

    loaded = AppConfig.load(settings)
    assert loaded.language == "en-US"
    assert loaded.enabled_features == ["web", "window"]
    assert loaded.default_provider == "sensevoice"
    assert loaded.default_model == "C:/models/sensevoice-small"
    assert loaded.sensevoice.model_dir == "C:/models/sensevoice-small"
    assert loaded.volcengine.api_key == "secret"


def test_multi_model_switch_round_trip(tmp_path: Path) -> None:
    """多模型配置能存盘再读出，active_model 决定用哪个。"""
    from b2t.user_config import InsightConfig, ModelProfile

    settings = Settings.from_workspace(tmp_path / ".b2t")
    config = AppConfig()
    config.insight = InsightConfig(
        active_model="deepseek",
        models={
            "deepseek": ModelProfile(
                base_url="https://api.deepseek.com/v1",
                api_key="k1",
                model="deepseek-chat",
            ),
            "qwen": ModelProfile(
                base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                api_key="k2",
                model="qwen-max",
            ),
        },
    )
    config.save(settings)

    loaded = AppConfig.load(settings).insight
    assert set(loaded.model_names) == {"deepseek", "qwen"}
    resolved = loaded.resolve_model()
    assert (resolved.alias, resolved.model, resolved.api_key) == ("deepseek", "deepseek-chat", "k1")


def test_resolve_model_override_and_unknown_alias(tmp_path: Path) -> None:
    from b2t.user_config import InsightConfig, ModelProfile

    cfg = InsightConfig(
        active_model="a",
        models={
            "a": ModelProfile(base_url="https://a/v1", api_key="ka", model="ma"),
            "b": ModelProfile(base_url="https://b/v1", api_key="kb", model="mb"),
            "c": ModelProfile(base_url="https://c/v1", api_key="kc", model="mc"),
        },
    )
    # --model 覆盖 active_model
    assert cfg.resolve_model("b").model == "mb"
    # 不存在的别名
    try:
        cfg.resolve_model("zzz")
    except ValueError as exc:
        assert "a" in str(exc) and "b" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("不存在的别名应报错")


def test_resolve_model_reports_missing_fields() -> None:
    from b2t.user_config import InsightConfig, ModelProfile

    cfg = InsightConfig(active_model="broken", models={"broken": ModelProfile(base_url="u")})
    try:
        cfg.resolve_model()
    except ValueError as exc:
        message = str(exc)
        assert "api_key" in message and "model" in message
    else:  # pragma: no cover
        raise AssertionError("字段不全应报错")


def test_legacy_enabled_field_in_json_is_ignored() -> None:
    """老配置里遗留的 enabled 字段直接忽略：选谁只由 active_model 决定。"""
    from b2t.user_config import InsightConfig

    cfg = InsightConfig.from_dict(
        {
            "active_model": "qwen",
            "models": {
                "deepseek": {"base_url": "u1", "api_key": "k1", "model": "m1", "enabled": True},
                "qwen": {"base_url": "u2", "api_key": "k2", "model": "m2", "enabled": False},
            },
        }
    )
    assert not hasattr(cfg.models["qwen"], "enabled")
    # enabled=False 不再拦截
    assert cfg.resolve_model().alias == "qwen"


def test_active_model_incomplete_fails_loudly() -> None:
    """active_model 指向字段不全的模型时直接报错，不偷偷回退到别的模型。"""
    from b2t.user_config import InsightConfig, ModelProfile

    cfg = InsightConfig(
        active_model="qwen",
        models={
            "deepseek": ModelProfile(base_url="u1", api_key="k1", model="m1"),
            "qwen": ModelProfile(base_url="u2"),
        },
    )
    try:
        cfg.resolve_model()
    except ValueError as exc:
        assert "qwen" in str(exc) and "api_key" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("应报错而不是回退")


def test_no_active_model_falls_back_to_first_ready() -> None:
    """没写 active_model 时，用第一个字段齐全的模型。"""
    from b2t.user_config import InsightConfig, ModelProfile

    cfg = InsightConfig(
        models={
            "empty": ModelProfile(base_url="u0"),
            "ok": ModelProfile(base_url="u1", api_key="k1", model="m1"),
        },
    )
    assert cfg.resolve_model().alias == "ok"


def test_legacy_single_model_still_works() -> None:
    """旧配置（只有 llm_base_url/llm_api_key/llm_model）无需迁移即可用。"""
    from b2t.user_config import InsightConfig

    cfg = InsightConfig(
        llm_base_url="https://api.deepseek.com/v1",
        llm_api_key="sk-legacy",
        llm_model="deepseek-chat",
    )
    assert cfg.model_names == ["default"]
    resolved = cfg.resolve_model()
    assert resolved.alias == "default"
    assert resolved.model == "deepseek-chat"


def test_env_overrides_active_model(monkeypatch, tmp_path: Path) -> None:
    """B2T_LLM_* 环境变量优先级最高，覆盖选中模型的对应字段。"""
    from b2t.user_config import InsightConfig, ModelProfile

    cfg = InsightConfig(
        active_model="a",
        models={"a": ModelProfile(base_url="https://a/v1", api_key="ka", model="ma")},
    )
    monkeypatch.setenv("B2T_LLM_MODEL", "env-model")
    resolved = cfg.resolve_model()
    assert resolved.model == "env-model"
    assert resolved.base_url == "https://a/v1"
    assert resolved.source == "env"


def test_insight_config_from_dict_tolerates_unknown_keys() -> None:
    """config.json 里有新版本才认识的字段时不炸。"""
    from b2t.user_config import InsightConfig

    cfg = InsightConfig.from_dict(
        {
            "active_model": "x",
            "models": {"x": {"base_url": "u", "api_key": "k", "model": "m", "unknown": 1}},
            "future_field": "whatever",
        }
    )
    assert cfg.active_model == "x"
    assert cfg.models["x"].model == "m"


def test_full_chat_completions_url_is_used_verbatim() -> None:
    """config 里写完整调用地址时原样使用，不再拼 /v1 或后缀。"""
    from b2t.llm import normalize_chat_endpoint
    from b2t.user_config import InsightConfig, ModelProfile

    url = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
    cfg = InsightConfig(
        active_model="qwen",
        models={"qwen": ModelProfile(base_url=url, api_key="k", model="qwen-max")},
    )
    resolved = cfg.resolve_model()
    assert resolved.base_url == url
    assert normalize_chat_endpoint(resolved.base_url) == url


def test_base_url_without_suffix_still_gets_chat_completions() -> None:
    """只写到 /v1 的旧写法仍然自动补全。"""
    from b2t.llm import normalize_chat_endpoint

    assert (
        normalize_chat_endpoint("https://api.deepseek.com/v1")
        == "https://api.deepseek.com/v1/chat/completions"
    )
