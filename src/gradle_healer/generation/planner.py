"""Planner generation logic: invokes a BaseChatModel to produce a validated CodePatchPlan."""

import json
import logging
from collections.abc import Mapping
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage

from gradle_healer.core.schemas import CodePatchPlan, TargetClassContext
from gradle_healer.core.state import AgentError, AgentErrorCode, AgentStage, TargetLocation
from gradle_healer.core.validation import PlanIssue, validate_plan_against_context
from gradle_healer.prompts.planner import PROMPT_VERSION, build_planner_messages

logger = logging.getLogger(__name__)

_MESSAGE_MAX_CHARS = 500
_MODEL_OUTPUT_MAX_CHARS = 20_000
_MAX_PLAN_ISSUES = 20
_ELLIPSIS = "…"


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - len(_ELLIPSIS)] + _ELLIPSIS


def _planner_error(
    code: AgentErrorCode,
    message: str,
    *,
    model_output: str | None = None,
    plan_issues: list[PlanIssue] | None = None,
) -> AgentError:
    return AgentError(
        stage=AgentStage.PLANNER,
        code=code,
        message=_truncate(message, _MESSAGE_MAX_CHARS),
        plan_issues=plan_issues or [],
        model_output=(
            _truncate(model_output, _MODEL_OUTPUT_MAX_CHARS) if model_output is not None else None
        ),
    )


def _message_char_count(messages: list[BaseMessage]) -> int:
    total = 0
    for message in messages:
        content = message.content
        if isinstance(content, str):
            total += len(content)
        else:
            total += len(str(content))
    return total


def _format_model_output(raw: BaseMessage) -> str:
    parts: list[str] = []
    if isinstance(raw, AIMessage) and raw.tool_calls:
        parts.append(json.dumps(raw.tool_calls, default=str))
    if isinstance(raw, AIMessage) and raw.invalid_tool_calls:
        parts.append(json.dumps(raw.invalid_tool_calls, default=str))
    text = raw.text
    if text:
        parts.append(text)
    return _truncate("\n".join(parts), _MODEL_OUTPUT_MAX_CHARS)


def _is_truncated(raw: BaseMessage) -> bool:
    meta = raw.response_metadata
    if not isinstance(meta, Mapping):
        return False
    stop_reason = meta.get("stop_reason")
    finish_reason = meta.get("finish_reason")
    return stop_reason == "max_tokens" or finish_reason in ("length", "max_tokens")


def _log_token_usage(raw: BaseMessage) -> None:
    usage: Any = None
    if isinstance(raw, AIMessage) and raw.usage_metadata is not None:
        usage = raw.usage_metadata
    elif isinstance(raw.response_metadata, Mapping):
        usage = raw.response_metadata.get("usage")
    if usage is not None:
        logger.info("Planner token usage (prompt=%s): %s", PROMPT_VERSION, usage)


async def plan_tests(
    model: BaseChatModel,
    target: TargetLocation,
    context: TargetClassContext,
) -> CodePatchPlan | AgentError:
    """Invoke ``model`` with structured output to plan unit tests for ``context``."""
    messages = build_planner_messages(target, context)
    logger.info(
        "Invoking planner (prompt=%s, chars=%d, target=%s)",
        PROMPT_VERSION,
        _message_char_count(messages),
        context.fully_qualified_name,
    )

    structured = model.with_structured_output(CodePatchPlan, include_raw=True)
    result = await structured.ainvoke(messages)

    if not isinstance(result, Mapping):
        return _planner_error(
            AgentErrorCode.NO_PLAN,
            f"Structured model returned unexpected payload type: {type(result).__name__}",
        )

    raw = result.get("raw")
    parsed = result.get("parsed")
    parsing_error = result.get("parsing_error")

    if not isinstance(raw, BaseMessage):
        return _planner_error(
            AgentErrorCode.NO_PLAN,
            "Structured model response did not include a raw message",
        )

    _log_token_usage(raw)
    model_output = _format_model_output(raw)

    # 1. Truncation always takes priority over partial/missing tool-call errors.
    if _is_truncated(raw):
        return _planner_error(
            AgentErrorCode.OUTPUT_TRUNCATED,
            "Planner output was truncated before completing a valid plan",
            model_output=model_output,
        )

    # 2. Schema validation, parse error, or malformed tool-call JSON.
    if parsing_error is not None:
        return _planner_error(
            AgentErrorCode.INVALID_PLAN,
            f"Planner output failed CodePatchPlan validation: {parsing_error}",
            model_output=model_output,
        )
    if isinstance(raw, AIMessage) and raw.invalid_tool_calls:
        return _planner_error(
            AgentErrorCode.INVALID_PLAN,
            "Planner emitted malformed tool-call JSON that could not be parsed",
            model_output=model_output,
        )

    # 3. Missing tool call / parsed plan.
    if not isinstance(parsed, CodePatchPlan):
        return _planner_error(
            AgentErrorCode.NO_PLAN,
            "Planner response did not contain a CodePatchPlan tool call",
            model_output=model_output,
        )

    # 4. Deterministic cross-checks against TargetClassContext.
    issues = validate_plan_against_context(parsed, context)
    if issues:
        return _planner_error(
            AgentErrorCode.INCONSISTENT_PLAN,
            f"Planner produced {len(issues)} inconsistency issue(s) against TargetClassContext",
            plan_issues=issues[:_MAX_PLAN_ISSUES],
            model_output=model_output,
        )

    return parsed
