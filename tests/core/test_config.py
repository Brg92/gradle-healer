"""Offline unit tests for gradle_healer.core.config."""

import warnings

import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import ValidationError

from gradle_healer.core.config import (
    DEFAULT_BUILD_TIMEOUT_SECONDS,
    DEFAULT_KIMI_BASE_URL,
    DEFAULT_LLM_MAX_RETRIES,
    DEFAULT_LLM_TIMEOUT_SECONDS,
    DEFAULT_MAX_RETRIES,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MODEL,
    ConfigurationError,
    Settings,
    load_settings,
    resolve_chat_model,
)
from gradle_healer.core.schemas import CodePatchPlan


def test_load_settings_defaults() -> None:
    settings = load_settings({})
    assert settings.model == DEFAULT_MODEL == "anthropic:claude-sonnet-5-5"
    assert settings.max_tokens == DEFAULT_MAX_TOKENS == 8192
    assert settings.llm_timeout_seconds == DEFAULT_LLM_TIMEOUT_SECONDS == 120.0
    assert settings.build_timeout_seconds == DEFAULT_BUILD_TIMEOUT_SECONDS == 600.0
    assert settings.max_retries == DEFAULT_MAX_RETRIES == 3


def test_load_settings_overrides() -> None:
    settings = load_settings(
        {
            "GRADLE_HEALER_MODEL": "anthropic:claude-haiku-4-5",
            "GRADLE_HEALER_MAX_TOKENS": "4096",
            "GRADLE_HEALER_LLM_TIMEOUT": "45.5",
            "GRADLE_HEALER_BUILD_TIMEOUT": "300",
        }
    )
    assert settings.model == "anthropic:claude-haiku-4-5"
    assert settings.max_tokens == 4096
    assert settings.llm_timeout_seconds == 45.5
    assert settings.build_timeout_seconds == 300.0


def test_settings_schema_invariants() -> None:
    schema = Settings.model_json_schema()
    assert schema.get("description")
    assert Settings.model_config.get("frozen") is True
    assert Settings.model_config.get("extra") == "forbid"
    for field_name, field_info in Settings.model_fields.items():
        assert field_info.description, f"missing description on Settings.{field_name}"

    with pytest.raises(ValidationError):
        Settings.model_validate({"unknown": 1})


@pytest.mark.parametrize(
    "bad_model",
    [
        "",
        "   ",
        "anthropic",
        ":claude-sonnet-5-5",
        "anthropic:",
        "anthropic:claude sonnet",
        "anth ropic:claude-sonnet-5-5",
    ],
)
def test_load_settings_rejects_malformed_model(bad_model: str) -> None:
    with pytest.raises(ConfigurationError):
        load_settings({"GRADLE_HEALER_MODEL": bad_model})


@pytest.mark.parametrize("raw", ["0", "5", "10"])
def test_load_settings_max_retries_overrides(raw: str) -> None:
    settings = load_settings({"GRADLE_HEALER_MAX_RETRIES": raw})
    assert settings.max_retries == int(raw)


@pytest.mark.parametrize(
    ("env_name", "bad_value"),
    [
        ("GRADLE_HEALER_MAX_TOKENS", ""),
        ("GRADLE_HEALER_MAX_TOKENS", "abc"),
        ("GRADLE_HEALER_MAX_TOKENS", "0"),
        ("GRADLE_HEALER_MAX_TOKENS", "-10"),
        ("GRADLE_HEALER_MAX_TOKENS", "200001"),
        ("GRADLE_HEALER_LLM_TIMEOUT", ""),
        ("GRADLE_HEALER_LLM_TIMEOUT", "nope"),
        ("GRADLE_HEALER_LLM_TIMEOUT", "0"),
        ("GRADLE_HEALER_LLM_TIMEOUT", "-5"),
        ("GRADLE_HEALER_LLM_TIMEOUT", "nan"),
        ("GRADLE_HEALER_LLM_TIMEOUT", "inf"),
        ("GRADLE_HEALER_BUILD_TIMEOUT", "0"),
        ("GRADLE_HEALER_BUILD_TIMEOUT", "inf"),
        ("GRADLE_HEALER_BUILD_TIMEOUT", "nan"),
        ("GRADLE_HEALER_MAX_RETRIES", ""),
        ("GRADLE_HEALER_MAX_RETRIES", "abc"),
        ("GRADLE_HEALER_MAX_RETRIES", "-1"),
        ("GRADLE_HEALER_MAX_RETRIES", "11"),
    ],
)
def test_load_settings_rejects_invalid_numeric_values(env_name: str, bad_value: str) -> None:
    with pytest.raises(ConfigurationError, match=env_name):
        load_settings({env_name: bad_value})


def test_resolve_chat_model_unknown_provider() -> None:
    settings = Settings(model="unknown:some-model")
    with pytest.raises(ConfigurationError, match=r"anthropic.*gemini.*kimi"):
        resolve_chat_model(settings, {})


@pytest.mark.parametrize("environ", [{}, {"ANTHROPIC_API_KEY": ""}, {"ANTHROPIC_API_KEY": "   "}])
def test_resolve_chat_model_missing_or_blank_api_key(environ: dict[str, str]) -> None:
    settings = Settings()
    with pytest.raises(ConfigurationError, match="ANTHROPIC_API_KEY"):
        resolve_chat_model(settings, environ)


def test_resolve_chat_model_anthropic_offline() -> None:
    settings = Settings(
        model="anthropic:claude-sonnet-5-5",
        max_tokens=4096,
        llm_timeout_seconds=90.0,
    )
    model = resolve_chat_model(settings, {"ANTHROPIC_API_KEY": "sk-ant-test"})
    assert isinstance(model, BaseChatModel)
    assert isinstance(model, ChatAnthropic)
    assert model.model == "claude-sonnet-5-5"
    assert model.max_tokens == 4096
    assert model.default_request_timeout == 90.0
    assert model.max_retries == DEFAULT_LLM_MAX_RETRIES == 2

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        model.with_structured_output(CodePatchPlan, include_raw=True)
    assert caught == []


def test_resolve_chat_model_gemini_offline() -> None:
    settings = Settings(
        model="gemini:gemini-helium",
        max_tokens=4096,
        llm_timeout_seconds=90.0,
    )
    model = resolve_chat_model(settings, {"GEMINI_API_KEY": "test-gemini-key"})
    assert isinstance(model, BaseChatModel)
    assert isinstance(model, ChatGoogleGenerativeAI)
    assert model.model == "gemini-helium"
    assert model.max_output_tokens == 4096
    assert model.timeout == 90.0
    assert model.max_retries == DEFAULT_LLM_MAX_RETRIES == 2


@pytest.mark.parametrize("environ", [{}, {"GEMINI_API_KEY": ""}, {"GEMINI_API_KEY": "   "}])
def test_resolve_chat_model_gemini_missing_or_blank_api_key(environ: dict[str, str]) -> None:
    settings = Settings(model="gemini:gemini-helium")
    with pytest.raises(ConfigurationError, match="GEMINI_API_KEY"):
        resolve_chat_model(settings, environ)


def test_resolve_chat_model_kimi_default_base_url_offline() -> None:
    settings = Settings(
        model="kimi:kimi-k3",
        max_tokens=4096,
        llm_timeout_seconds=75.0,
    )
    model = resolve_chat_model(settings, {"KIMI_API_KEY": "sk-kimi-test"})
    assert isinstance(model, BaseChatModel)
    assert isinstance(model, ChatAnthropic)
    assert model.model == "kimi-k3"
    assert model.anthropic_api_url == DEFAULT_KIMI_BASE_URL == "https://api.moonshot.ai/anthropic"
    assert model.max_tokens == 4096
    assert model.default_request_timeout == 75.0
    assert model.max_retries == DEFAULT_LLM_MAX_RETRIES == 2


def test_resolve_chat_model_kimi_custom_base_url_offline() -> None:
    settings = Settings(model="kimi:kimi-k3.1-pro")
    model = resolve_chat_model(
        settings,
        {
            "KIMI_API_KEY": "sk-kimi-test",
            "KIMI_BASE_URL": "https://api.moonshot.cn/anthropic",
        },
    )
    assert isinstance(model, ChatAnthropic)
    assert model.model == "kimi-k3.1-pro"
    assert model.anthropic_api_url == "https://api.moonshot.cn/anthropic"


@pytest.mark.parametrize("environ", [{}, {"KIMI_API_KEY": ""}, {"KIMI_API_KEY": "   "}])
def test_resolve_chat_model_kimi_missing_or_blank_api_key(environ: dict[str, str]) -> None:
    settings = Settings(model="kimi:kimi-k3")
    with pytest.raises(ConfigurationError, match="KIMI_API_KEY"):
        resolve_chat_model(settings, environ)


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "ftp://api.moonshot.ai",
        "https://bad url",
    ],
)
def test_resolve_chat_model_kimi_rejects_malformed_base_url(bad_url: str) -> None:
    settings = Settings(model="kimi:kimi-k3")
    with pytest.raises(ConfigurationError, match="KIMI_BASE_URL"):
        resolve_chat_model(
            settings,
            {"KIMI_API_KEY": "sk-kimi-test", "KIMI_BASE_URL": bad_url},
        )
