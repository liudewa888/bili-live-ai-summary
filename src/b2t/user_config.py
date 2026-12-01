from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field

from b2t.config import Settings
from b2t.i18n import DEFAULT_LANGUAGE, normalize_language

ALL_PROVIDERS = ("whisper", "sensevoice", "volcengine")
ALL_FEATURES = ("web", "server", "window")


@dataclass(slots=True)
class SenseVoiceConfig:
    model_dir: str = ""
    language: str = "auto"
    use_itn: bool = True


@dataclass(slots=True)
class VolcengineConfig:
    api_key: str = ""
    app_key: str = ""
    access_key: str = ""
    resource_id: str = "volc.bigasr.auc_turbo"
    model_name: str = "bigmodel"
    use_itn: bool = True


@dataclass(slots=True)
class ModelProfile:
    """config.json 里的一个 LLM 配置项（一个别名声明的独立模型）。

    没有单独的 enabled 开关：用哪个只由 InsightConfig.active_model（或 CLI --model）决定。
    """

    base_url: str = ""
    api_key: str = ""
    model: str = ""

    @property
    def ready(self) -> bool:
        """三项齐全才算真的能调用。"""
        return bool(self.base_url.strip() and self.api_key.strip() and self.model.strip())

    def missing_fields(self) -> list[str]:
        return [
            name
            for name, value in (
                ("base_url", self.base_url),
                ("api_key", self.api_key),
                ("model", self.model),
            )
            if not str(value).strip()
        ]


@dataclass(slots=True)
class ResolvedModel:
    """已经解析好的「本次要用哪个模型」。"""

    alias: str
    base_url: str
    api_key: str
    model: str
    source: str = "config"  # config=来自 models 段；legacy=旧单模型字段；env=环境变量覆盖


@dataclass(slots=True)
class InsightConfig:
    """转写完成后的 AI 洞察：LLM 分析 → 生成海报 → 推送钉钉。"""

    enabled: bool = True           # 转写完成后自动执行；B2T_INSIGHT=0 可整体关闭
    active_model: str = ""         # 当前生效的模型别名；一次只能用其中一个
    models: dict[str, ModelProfile] = field(default_factory=dict)  # 多模型配置：别名 → 配置
    llm_base_url: str = ""         # 旧版单模型字段，保留兼容；B2T_LLM_BASE_URL 优先
    llm_api_key: str = ""          # B2T_LLM_API_KEY 优先
    llm_model: str = ""            # B2T_LLM_MODEL 优先
    prompt_file: str = ""          # 自定义提示词模板文件；空则用内置模板
    poster_mode: str = "local"     # local=Pillow 精确绘制；model=图片生成模型（失败回退 local）
    image_base_url: str = ""       # 图片生成模型地址；B2T_IMAGE_BASE_URL 优先
    image_api_key: str = ""        # B2T_IMAGE_API_KEY 优先
    image_model: str = ""          # B2T_IMAGE_MODEL 优先
    image_size: str = "1024x1792"
    image_public_url: str = ""     # 海报的公网访问前缀；配置后钉钉消息里带图
    brand: str = "AI概要.视频(B站)"  # 海报小标 + 钉钉消息标题前缀；B2T_BRAND 优先

    # ---------- 多模型解析 ----------

    def profiles(self) -> dict[str, ModelProfile]:
        """所有可用模型：models 段 + 旧版单模型字段（记为 default）。"""
        profiles = {alias.lower(): profile for alias, profile in self.models.items()}
        if not profiles and (self.llm_base_url or self.llm_api_key or self.llm_model):
            profiles["default"] = ModelProfile(
                base_url=self.llm_base_url,
                api_key=self.llm_api_key,
                model=self.llm_model,
            )
        return profiles

    @property
    def model_names(self) -> list[str]:
        return list(self.profiles())

    def resolve_model(self, alias: str | None = None) -> ResolvedModel:
        """解析本次实际使用的模型（一次只有一个）。

        优先级：显式别名（CLI --model）> active_model > 第一个字段齐全的模型。
        别名不存在、字段没填全时抛 ValueError，并把可用别名都列出来。
        """
        profiles = self.profiles()
        wanted = (alias or self.active_model or "").strip().lower()

        if wanted:
            profile = profiles.get(wanted)
            if profile is None:
                available = "、".join(profiles) or "（无，请先在 config.json 里配置 models）"
                raise ValueError(f"没有名为 {wanted} 的模型，可用：{available}")
            missing = profile.missing_fields()
            if missing:
                raise ValueError(
                    f"模型 {wanted} 配置不全，缺少：" + "、".join(missing)
                    + f"（见 config.json → insight.models.{wanted}）"
                )
            resolved = ResolvedModel(
                alias=wanted,
                base_url=profile.base_url,
                api_key=profile.api_key,
                model=profile.model,
            )
        else:
            usable = {n: p for n, p in profiles.items() if p.ready}
            if not usable:
                if profiles:
                    detail = "；".join(
                        f"{n} 缺 {'、'.join(p.missing_fields())}" for n, p in profiles.items()
                    )
                    raise ValueError(
                        f"没有可用的模型：{detail}。"
                        "请在 config.json → insight.models 里补全，或 b2t switch <别名> 选一个"
                    )
                # 完全没有配置：交给下游 ChatClient 报缺字段
                resolved = ResolvedModel(
                    alias="",
                    base_url=self.llm_base_url,
                    api_key=self.llm_api_key,
                    model=self.llm_model,
                )
            else:
                name = next(iter(usable))
                profile = usable[name]
                resolved = ResolvedModel(
                    alias=name,
                    base_url=profile.base_url,
                    api_key=profile.api_key,
                    model=profile.model,
                )

        # 环境变量最高优先级（避免密钥明文落盘）
        base_url = os.environ.get("B2T_LLM_BASE_URL", "").strip()
        api_key = os.environ.get("B2T_LLM_API_KEY", "").strip()
        model = os.environ.get("B2T_LLM_MODEL", "").strip()
        if base_url or api_key or model:
            resolved = ResolvedModel(
                alias=resolved.alias,
                base_url=base_url or resolved.base_url,
                api_key=api_key or resolved.api_key,
                model=model or resolved.model,
                source="env",
            )
        return resolved

    @classmethod
    def from_dict(cls, data: dict | None) -> "InsightConfig":
        """从 config.json 的 insight 段构造；容忍未知字段与 models 的嵌套结构。"""
        payload = dict(data or {})
        raw_models = payload.pop("models", None) or {}
        known = {f for f in cls.__dataclass_fields__} - {"models"}
        clean = {k: v for k, v in payload.items() if k in known}
        profile_fields = {f for f in ModelProfile.__dataclass_fields__}
        models = {
            str(alias).strip().lower(): ModelProfile(
                **{k: v for k, v in dict(profile or {}).items() if k in profile_fields}
            )
            for alias, profile in raw_models.items()
            if str(alias).strip()
        }
        return cls(models=models, **clean)



@dataclass(slots=True)
class AppConfig:
    language: str = DEFAULT_LANGUAGE
    enabled_providers: list[str] = field(default_factory=lambda: ["whisper"])
    enabled_features: list[str] = field(default_factory=lambda: ["window"])
    default_provider: str = "whisper"
    default_model: str = "small"
    media_retention_days: int = 30  # downloads/audio 中间产物保留天数；0 = 不自动清理
    sensevoice: SenseVoiceConfig = field(default_factory=SenseVoiceConfig)
    volcengine: VolcengineConfig = field(default_factory=VolcengineConfig)
    insight: InsightConfig = field(default_factory=InsightConfig)

    @classmethod
    def load(cls, settings: Settings) -> "AppConfig":
        if not settings.config_path.exists():
            return cls()

        data = json.loads(settings.config_path.read_text(encoding="utf-8"))
        enabled = data.get("enabled_providers")
        if enabled is None:
            # backwards compat: old configs only had default_provider
            enabled = [data.get("default_provider", "whisper")]
        features = data.get("enabled_features", ["window"])
        try:
            retention = max(0, int(data.get("media_retention_days", 30)))
        except (TypeError, ValueError):
            retention = 30
        return cls(
            language=normalize_language(data.get("language")),
            enabled_providers=enabled,
            enabled_features=features,
            default_provider=data.get("default_provider", "whisper"),
            default_model=data.get("default_model", "small"),
            media_retention_days=retention,
            sensevoice=SenseVoiceConfig(**data.get("sensevoice", {})),
            volcengine=VolcengineConfig(**data.get("volcengine", {})),
            insight=InsightConfig.from_dict(data.get("insight", {})),
        )

    def save(self, settings: Settings) -> None:
        settings.ensure_directories()
        settings.config_path.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
