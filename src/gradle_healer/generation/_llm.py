"""Shared internal helpers for LLM-backed generation stages."""

import json
import logging
from collections.abc import Mapping
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage

MESSAGE_MAX_CHARS = 500
MODEL_OUTPUT_MAX_CHARS = 20_000
ELLIPSIS = "…"


def truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - len(ELLIPSIS)] + ELLIPSIS


def message_char_count(messages: list[BaseMessage]) -> int:
    total = 0
    for message in messages:
        content = message.content
        if isinstance(content, str):
            total += len(content)
        else:
            total += len(str(content))
    return total


def is_truncated(raw: BaseMessage) -> bool:
    meta = raw.response_metadata
    if not isinstance(meta, Mapping):
        return False
    stop_reason = meta.get("stop_reason")
    finish_reason = meta.get("finish_reason")
    stop_hit = isinstance(stop_reason, str) and stop_reason.lower() == "max_tokens"
    finish_hit = isinstance(finish_reason, str) and finish_reason.lower() in (
        "length",
        "max_tokens",
    )
    return stop_hit or finish_hit


def format_structured_model_output(raw: BaseMessage) -> str:
    """Format tool calls, invalid tool calls, and text content for error diagnostics."""
    parts: list[str] = []
    if isinstance(raw, AIMessage) and raw.tool_calls:
        parts.append(json.dumps(raw.tool_calls, default=str))
    if isinstance(raw, AIMessage) and raw.invalid_tool_calls:
        parts.append(json.dumps(raw.invalid_tool_calls, default=str))
    text = raw.text
    if text:
        parts.append(text)
    return truncate("\n".join(parts), MODEL_OUTPUT_MAX_CHARS)


def log_token_usage(
    stage_logger: logging.Logger,
    stage_name: str,
    prompt_version: str,
    raw: BaseMessage,
) -> None:
    usage: Any = None
    if isinstance(raw, AIMessage) and raw.usage_metadata is not None:
        usage = raw.usage_metadata
    elif isinstance(raw.response_metadata, Mapping):
        usage = raw.response_metadata.get("usage")
    if usage is not None:
        stage_logger.info("%s token usage (prompt=%s): %s", stage_name, prompt_version, usage)
