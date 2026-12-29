"""Offline unit tests for gradle_healer.generation.reflector."""

import json
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.base import LanguageModelInput
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.runnables import Runnable, RunnableLambda
from pydantic import BaseModel

from gradle_healer.core.schemas import (
    BuildResult,
    CodePatchPlan,
    CompilationError,
    FailureKind,
    ModuleKind,
    ReflectionCategory,
    ReflectionFeedback,
    SourceLocation,
    TargetClassContext,
)
from gradle_healer.core.state import (
    AgentError,
    AgentErrorCode,
    AgentStage,
    GeneratedTest,
    TargetLocation,
)
from gradle_healer.generation import reflect_on_failure
from tests.core.user_view_model import SOURCE_FILE, TEST_FILE, context_data, plan_data
from tests.fakes import ScriptedChatModel, text_reply, tool_call_reply


def _target() -> TargetLocation:
    return TargetLocation(
        module=":core",
        module_kind=ModuleKind.JVM,
        source_file=SOURCE_FILE,
        test_source_root="core/src/test/kotlin",
    )


def _context() -> TargetClassContext:
    return TargetClassContext.model_validate(context_data())


def _plan() -> CodePatchPlan:
    return CodePatchPlan.model_validate(plan_data())


def _current_test() -> GeneratedTest:
    return GeneratedTest(path=TEST_FILE, content="package com.example.sandbox\nclass T\n")


def _build_result() -> BuildResult:
    return BuildResult(
        task=":core:test",
        exit_code=1,
        timed_out=False,
        duration_seconds=1.0,
        failed_task=":core:compileTestKotlin",
        failure_kind=FailureKind.COMPILE_ERROR,
        errors=[
            CompilationError(
                location=SourceLocation(file=TEST_FILE, line=1, column=1),
                message="Unresolved reference: runTest",
                is_primary=True,
            )
        ],
        stdout="",
        stderr="",
    )


def _feedback_data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "category": "unresolved_reference",
        "root_cause": "Missing runTest import.",
        "fixes": ["Add `import kotlinx.coroutines.test.runTest`."],
    }
    data.update(overrides)
    return data


async def test_reflect_on_failure_happy_path() -> None:
    payload = _feedback_data()
    model = ScriptedChatModel(messages=iter([tool_call_reply(ReflectionFeedback, payload)]))

    result = await reflect_on_failure(
        model,
        _target(),
        _context(),
        _plan(),
        _current_test(),
        _build_result(),
    )

    assert isinstance(result, ReflectionFeedback)
    assert result.category is ReflectionCategory.UNRESOLVED_REFERENCE
    assert len(model.calls) == 1
    assert isinstance(model.calls[0][0], SystemMessage)
    assert isinstance(model.calls[0][1], HumanMessage)
    assert model.bound_tools == [ReflectionFeedback]


async def test_reflect_on_failure_truncated_uppercase_max_tokens() -> None:
    reply = text_reply("partial", response_metadata={"finish_reason": "MAX_TOKENS"})
    model = ScriptedChatModel(messages=iter([reply]))

    result = await reflect_on_failure(
        model, _target(), _context(), _plan(), _current_test(), _build_result()
    )

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.REFLECTOR
    assert result.code is AgentErrorCode.OUTPUT_TRUNCATED


async def test_reflect_on_failure_empty_response_with_parse_error_returns_no_reflection() -> None:
    class _EmptyJsonSchemaModel(ScriptedChatModel):
        def with_structured_output(
            self,
            schema: dict[str, Any] | type,
            *,
            include_raw: bool = False,
            **kwargs: Any,
        ) -> Runnable[LanguageModelInput, dict[str, Any] | BaseModel]:
            def _invoke(_: LanguageModelInput) -> dict[str, Any]:
                return {
                    "raw": AIMessage(content=""),
                    "parsed": None,
                    "parsing_error": OutputParserException("Invalid json output: "),
                }

            return RunnableLambda(_invoke)

    model = _EmptyJsonSchemaModel(messages=iter([]))

    result = await reflect_on_failure(
        model, _target(), _context(), _plan(), _current_test(), _build_result()
    )

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.REFLECTOR
    assert result.code is AgentErrorCode.NO_REFLECTION


async def test_reflect_on_failure_invalid_schema_returns_invalid_reflection() -> None:
    bad_payload = _feedback_data(fixes=[])
    model = ScriptedChatModel(messages=iter([tool_call_reply(ReflectionFeedback, bad_payload)]))

    result = await reflect_on_failure(
        model, _target(), _context(), _plan(), _current_test(), _build_result()
    )

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.REFLECTOR
    assert result.code is AgentErrorCode.INVALID_REFLECTION
    assert result.model_output is not None


async def test_reflect_on_failure_invalid_tool_calls_preserves_args() -> None:
    reply = AIMessage(
        content="",
        invalid_tool_calls=[
            {
                "name": "ReflectionFeedback",
                "args": '{"category": "mockk',
                "id": "call_bad",
                "error": "Invalid JSON",
                "type": "invalid_tool_call",
            }
        ],
    )
    model = ScriptedChatModel(messages=iter([reply]))

    result = await reflect_on_failure(
        model, _target(), _context(), _plan(), _current_test(), _build_result()
    )

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.REFLECTOR
    assert result.code is AgentErrorCode.INVALID_REFLECTION
    assert result.model_output is not None
    assert json.loads(result.model_output)[0]["args"] == '{"category": "mockk'


async def test_reflect_on_failure_block_list_text_returns_no_reflection() -> None:
    reply = AIMessage(content=[{"type": "text", "text": "plain reflection without tool"}])
    model = ScriptedChatModel(messages=iter([reply]))

    result = await reflect_on_failure(
        model, _target(), _context(), _plan(), _current_test(), _build_result()
    )

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.REFLECTOR
    assert result.code is AgentErrorCode.NO_REFLECTION
    assert result.model_output == "plain reflection without tool"
