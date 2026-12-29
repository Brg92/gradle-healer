"""Reflector generation logic: diagnoses a failed verification build into ReflectionFeedback."""

import logging
from collections.abc import Mapping

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage

from gradle_healer.core.schemas import (
    BuildResult,
    CodePatchPlan,
    ReflectionFeedback,
    TargetClassContext,
)
from gradle_healer.core.state import (
    AgentError,
    AgentErrorCode,
    AgentStage,
    GeneratedTest,
    TargetLocation,
)
from gradle_healer.generation._llm import (
    MESSAGE_MAX_CHARS,
    MODEL_OUTPUT_MAX_CHARS,
    format_structured_model_output,
    is_truncated,
    log_token_usage,
    message_char_count,
    truncate,
)
from gradle_healer.prompts.reflector import PROMPT_VERSION, build_reflector_messages

logger = logging.getLogger(__name__)


def _reflector_error(
    code: AgentErrorCode,
    message: str,
    *,
    model_output: str | None = None,
) -> AgentError:
    return AgentError(
        stage=AgentStage.REFLECTOR,
        code=code,
        message=truncate(message, MESSAGE_MAX_CHARS),
        model_output=(
            truncate(model_output, MODEL_OUTPUT_MAX_CHARS) if model_output is not None else None
        ),
    )


async def reflect_on_failure(
    model: BaseChatModel,
    target: TargetLocation,
    context: TargetClassContext,
    plan: CodePatchPlan,
    current_test: GeneratedTest,
    build_result: BuildResult,
    *,
    previous_test: GeneratedTest | None = None,
    attempt: int = 1,
) -> ReflectionFeedback | AgentError:
    """Invoke ``model`` with structured output to diagnose a failed test verification build."""
    messages = build_reflector_messages(
        target,
        context,
        plan,
        current_test,
        build_result,
        previous_test=previous_test,
        attempt=attempt,
    )
    failure_kind = build_result.failure_kind.value if build_result.failure_kind else None
    logger.info(
        "Invoking reflector (prompt=%s, chars=%d, target=%s, attempt=%d, failure_kind=%s)",
        PROMPT_VERSION,
        message_char_count(messages),
        context.fully_qualified_name,
        attempt,
        failure_kind,
    )

    structured = model.with_structured_output(ReflectionFeedback, include_raw=True)
    result = await structured.ainvoke(messages)

    # 1. Unexpected payload or missing raw message.
    if not isinstance(result, Mapping):
        return _reflector_error(
            AgentErrorCode.NO_REFLECTION,
            f"Structured model returned unexpected payload type: {type(result).__name__}",
        )

    raw = result.get("raw")
    parsed = result.get("parsed")
    parsing_error = result.get("parsing_error")

    if not isinstance(raw, BaseMessage):
        return _reflector_error(
            AgentErrorCode.NO_REFLECTION,
            "Structured model response did not include a raw message",
        )

    log_token_usage(logger, "Reflector", PROMPT_VERSION, raw)
    model_output = format_structured_model_output(raw)

    # 2. Truncation always takes priority over empty/partial responses.
    if is_truncated(raw):
        return _reflector_error(
            AgentErrorCode.OUTPUT_TRUNCATED,
            "Reflector output was truncated before completing a valid diagnosis",
            model_output=model_output,
        )

    # 3. Empty response is NO_REFLECTION even if a json_schema parser set parsing_error.
    has_tool_activity = isinstance(raw, AIMessage) and bool(
        raw.tool_calls or raw.invalid_tool_calls
    )
    if not has_tool_activity and not raw.text.strip():
        return _reflector_error(
            AgentErrorCode.NO_REFLECTION,
            "Reflector response was empty and did not contain ReflectionFeedback",
            model_output=model_output,
        )

    # 4. Schema validation, parse error, or malformed tool-call JSON.
    if parsing_error is not None:
        return _reflector_error(
            AgentErrorCode.INVALID_REFLECTION,
            f"Reflector output failed ReflectionFeedback validation: {parsing_error}",
            model_output=model_output,
        )
    if isinstance(raw, AIMessage) and raw.invalid_tool_calls:
        return _reflector_error(
            AgentErrorCode.INVALID_REFLECTION,
            "Reflector emitted malformed tool-call JSON that could not be parsed",
            model_output=model_output,
        )

    # 5. Missing tool call / parsed reflection.
    if not isinstance(parsed, ReflectionFeedback):
        return _reflector_error(
            AgentErrorCode.NO_REFLECTION,
            "Reflector response did not contain a ReflectionFeedback tool call",
            model_output=model_output,
        )

    return parsed
