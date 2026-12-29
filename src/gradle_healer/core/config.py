"""Runtime configuration and chat-model provider resolution (Decisions D2, D12, D21)."""

import math
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.language_models.base import LanguageModelInput
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.runnables import Runnable
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

DEFAULT_MODEL = "anthropic:claude-sonnet-5-5"
DEFAULT_KIMI_BASE_URL = "https://api.moonshot.ai/anthropic"
DEFAULT_MAX_TOKENS = 8192
DEFAULT_LLM_MAX_RETRIES = 2
DEFAULT_LLM_TIMEOUT_SECONDS = 120.0
DEFAULT_BUILD_TIMEOUT_SECONDS = 600.0
DEFAULT_MAX_RETRIES = 3

_ENV_MODEL = "GRADLE_HEALER_MODEL"
_ENV_MAX_TOKENS = "GRADLE_HEALER_MAX_TOKENS"
_ENV_LLM_TIMEOUT = "GRADLE_HEALER_LLM_TIMEOUT"
_ENV_BUILD_TIMEOUT = "GRADLE_HEALER_BUILD_TIMEOUT"
_ENV_MAX_RETRIES = "GRADLE_HEALER_MAX_RETRIES"
_ENV_KIMI_BASE_URL = "KIMI_BASE_URL"


class ConfigurationError(ValueError):
    """Raised when runtime settings, provider names, or API keys are invalid or missing."""


@dataclass(frozen=True, slots=True)
class _ProviderSpec:
    api_key_env: str
    factory: Callable[[str, "Settings", str, Mapping[str, str]], BaseChatModel]


def _validate_base_url(env_name: str, raw: str) -> str:
    url = raw.strip()
    if not url:
        raise ConfigurationError(f"{env_name} must not be blank")
    if any(char.isspace() for char in url):
        raise ConfigurationError(f"{env_name} must not contain whitespace, got {raw!r}")
    if not url.startswith(("https://", "http://")):
        raise ConfigurationError(f"{env_name} must start with 'https://' or 'http://', got {raw!r}")
    return url


def _build_anthropic_model(
    model_id: str,
    settings: "Settings",
    api_key: str,
    environ: Mapping[str, str],
) -> BaseChatModel:
    _ = environ
    from langchain_anthropic import ChatAnthropic
    from pydantic import SecretStr

    class _AnthropicChatModel(ChatAnthropic):
        """ChatAnthropic wrapper defaulting structured output to native ``json_schema``."""

        def with_structured_output(
            self,
            schema: dict[str, Any] | type,
            *,
            include_raw: bool = False,
            method: Literal["function_calling", "json_schema"] = "json_schema",
            **kwargs: Any,
        ) -> Runnable[LanguageModelInput, dict[str, Any] | BaseModel]:
            return super().with_structured_output(
                schema,
                include_raw=include_raw,
                method=method,
                **kwargs,
            )

    return _AnthropicChatModel(
        model=model_id,
        max_tokens=settings.max_tokens,
        timeout=settings.llm_timeout_seconds,
        max_retries=DEFAULT_LLM_MAX_RETRIES,
        stop=None,
        api_key=SecretStr(api_key),
    )


def _build_kimi_model(
    model_id: str,
    settings: "Settings",
    api_key: str,
    environ: Mapping[str, str],
) -> BaseChatModel:
    if _ENV_KIMI_BASE_URL in environ:
        base_url = _validate_base_url(_ENV_KIMI_BASE_URL, environ[_ENV_KIMI_BASE_URL])
    else:
        base_url = DEFAULT_KIMI_BASE_URL

    from langchain_anthropic import ChatAnthropic
    from pydantic import SecretStr

    return ChatAnthropic(
        model=model_id,
        max_tokens=settings.max_tokens,
        timeout=settings.llm_timeout_seconds,
        max_retries=DEFAULT_LLM_MAX_RETRIES,
        stop=None,
        api_key=SecretStr(api_key),
        base_url=base_url,
    )


def _build_gemini_model(
    model_id: str,
    settings: "Settings",
    api_key: str,
    environ: Mapping[str, str],
) -> BaseChatModel:
    _ = environ
    from langchain_google_genai import ChatGoogleGenerativeAI
    from pydantic import SecretStr

    return ChatGoogleGenerativeAI(
        model=model_id,
        max_output_tokens=settings.max_tokens,
        timeout=settings.llm_timeout_seconds,
        max_retries=DEFAULT_LLM_MAX_RETRIES,
        google_api_key=SecretStr(api_key),
    )


_PROVIDERS: dict[str, _ProviderSpec] = {
    "anthropic": _ProviderSpec(api_key_env="ANTHROPIC_API_KEY", factory=_build_anthropic_model),
    "gemini": _ProviderSpec(api_key_env="GEMINI_API_KEY", factory=_build_gemini_model),
    "kimi": _ProviderSpec(api_key_env="KIMI_API_KEY", factory=_build_kimi_model),
}


class Settings(BaseModel):
    """Validated runtime configuration for a GradleHealer run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str = Field(
        default=DEFAULT_MODEL,
        max_length=200,
        description="LLM identifier in 'provider:model-id' format.",
    )
    max_tokens: int = Field(
        default=DEFAULT_MAX_TOKENS,
        ge=1,
        le=200_000,
        description="Maximum number of tokens the model may generate per call.",
    )
    llm_timeout_seconds: float = Field(
        default=DEFAULT_LLM_TIMEOUT_SECONDS,
        gt=0,
        description="Timeout in seconds for each LLM request; must be finite and positive.",
    )
    build_timeout_seconds: float = Field(
        default=DEFAULT_BUILD_TIMEOUT_SECONDS,
        gt=0,
        description="Timeout in seconds for each Gradle invocation; must be finite and positive.",
    )
    max_retries: int = Field(
        default=DEFAULT_MAX_RETRIES,
        ge=0,
        le=10,
        description="Maximum number of reflection/repair retries after the initial verification "
        "attempt.",
    )

    @field_validator("model")
    @classmethod
    def validate_model_spec(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("model must not be blank")
        if ":" not in stripped:
            raise ValueError(f"model must use 'provider:model-id' format, got {value!r}")
        provider, model_id = stripped.split(":", 1)
        if not provider or not model_id:
            raise ValueError(f"model must have non-empty provider and model-id, got {value!r}")
        if any(char.isspace() for char in provider) or any(char.isspace() for char in model_id):
            raise ValueError(f"model must not contain whitespace, got {value!r}")
        return stripped

    @field_validator("llm_timeout_seconds", "build_timeout_seconds")
    @classmethod
    def require_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError(f"timeout must be finite, got {value!r}")
        return value


_FIELD_TO_ENV: dict[str, str] = {
    "model": _ENV_MODEL,
    "max_tokens": _ENV_MAX_TOKENS,
    "llm_timeout_seconds": _ENV_LLM_TIMEOUT,
    "build_timeout_seconds": _ENV_BUILD_TIMEOUT,
    "max_retries": _ENV_MAX_RETRIES,
}


def _parse_int(env_name: str, raw: str, *, minimum: int, maximum: int) -> int:
    text = raw.strip()
    if not text:
        raise ConfigurationError(f"{env_name} must not be blank")
    try:
        value = int(text)
    except ValueError as exc:
        raise ConfigurationError(f"{env_name} must be an integer, got {raw!r}") from exc
    if value < minimum or value > maximum:
        raise ConfigurationError(f"{env_name} must be between {minimum} and {maximum}, got {raw!r}")
    return value


def _parse_float(env_name: str, raw: str) -> float:
    text = raw.strip()
    if not text:
        raise ConfigurationError(f"{env_name} must not be blank")
    try:
        value = float(text)
    except ValueError as exc:
        raise ConfigurationError(f"{env_name} must be a number, got {raw!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise ConfigurationError(f"{env_name} must be a finite positive number, got {raw!r}")
    return value


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Load and validate ``Settings`` from ``environ`` (defaults to ``os.environ``)."""
    env = os.environ if environ is None else environ
    values: dict[str, object] = {}

    if _ENV_MODEL in env:
        values["model"] = env[_ENV_MODEL]
    if _ENV_MAX_TOKENS in env:
        values["max_tokens"] = _parse_int(
            _ENV_MAX_TOKENS, env[_ENV_MAX_TOKENS], minimum=1, maximum=200_000
        )
    if _ENV_LLM_TIMEOUT in env:
        values["llm_timeout_seconds"] = _parse_float(_ENV_LLM_TIMEOUT, env[_ENV_LLM_TIMEOUT])
    if _ENV_BUILD_TIMEOUT in env:
        values["build_timeout_seconds"] = _parse_float(_ENV_BUILD_TIMEOUT, env[_ENV_BUILD_TIMEOUT])
    if _ENV_MAX_RETRIES in env:
        values["max_retries"] = _parse_int(
            _ENV_MAX_RETRIES, env[_ENV_MAX_RETRIES], minimum=0, maximum=10
        )

    try:
        return Settings.model_validate(values)
    except ValidationError as exc:
        details = "; ".join(
            f"{_FIELD_TO_ENV.get(str(err['loc'][0]), err['loc'][0])}: {err['msg']}"
            if err.get("loc")
            else err["msg"]
            for err in exc.errors()
        )
        raise ConfigurationError(f"Invalid configuration ({details})") from exc


def resolve_chat_model(
    settings: Settings,
    environ: Mapping[str, str] | None = None,
) -> BaseChatModel:
    """Resolve ``settings.model`` to a provider ``BaseChatModel``, failing fast on missing keys."""
    env = os.environ if environ is None else environ
    provider, model_id = settings.model.split(":", 1)
    spec = _PROVIDERS.get(provider)
    if spec is None:
        supported = ", ".join(sorted(_PROVIDERS))
        raise ConfigurationError(
            f"Unknown model provider {provider!r}; supported providers: {supported}"
        )
    api_key = env.get(spec.api_key_env, "").strip()
    if not api_key:
        raise ConfigurationError(
            f"Missing or blank API key environment variable {spec.api_key_env!r} "
            f"for provider {provider!r}"
        )
    return spec.factory(model_id, settings, api_key, env)
