"""Offline unit tests for gradle_healer.generation.planner."""

import json
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.base import LanguageModelInput
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.runnables import Runnable, RunnableLambda
from pydantic import BaseModel

from gradle_healer.core.schemas import CodePatchPlan, ModuleKind, TargetClassContext
from gradle_healer.core.state import AgentError, AgentErrorCode, AgentStage, TargetLocation
from gradle_healer.core.validation import PlanIssueCode
from gradle_healer.generation import plan_tests
from tests.core.user_view_model import SOURCE_FILE, case_data, context_data, plan_data
from tests.fakes.chat_model import ScriptedChatModel, text_reply, tool_call_reply


def _target() -> TargetLocation:
    return TargetLocation(
        module=":core",
        module_kind=ModuleKind.JVM,
        source_file=SOURCE_FILE,
        test_source_root="core/src/test/kotlin",
    )


def _context() -> TargetClassContext:
    return TargetClassContext.model_validate(context_data())


async def test_plan_tests_happy_path() -> None:
    payload = plan_data()
    model = ScriptedChatModel(messages=iter([tool_call_reply(CodePatchPlan, payload)]))

    result = await plan_tests(model, _target(), _context())

    assert isinstance(result, CodePatchPlan)
    assert result == CodePatchPlan.model_validate(payload)
    assert len(model.calls) == 1
    assert isinstance(model.calls[0][0], SystemMessage)
    assert isinstance(model.calls[0][1], HumanMessage)
    assert model.bound_tools == [CodePatchPlan]


async def test_plan_tests_truncated_wins_over_no_plan() -> None:
    reply = text_reply("partial text", response_metadata={"stop_reason": "max_tokens"})
    model = ScriptedChatModel(messages=iter([reply]))

    result = await plan_tests(model, _target(), _context())

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.PLANNER
    assert result.code is AgentErrorCode.OUTPUT_TRUNCATED
    assert result.model_output == "partial text"


async def test_plan_tests_truncated_wins_over_invalid_plan() -> None:
    reply = tool_call_reply(
        CodePatchPlan,
        {"kind": "generate_tests"},
        response_metadata={"stop_reason": "max_tokens"},
    )
    model = ScriptedChatModel(messages=iter([reply]))

    result = await plan_tests(model, _target(), _context())

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.PLANNER
    assert result.code is AgentErrorCode.OUTPUT_TRUNCATED


async def test_plan_tests_truncated_via_finish_reason_length() -> None:
    reply = text_reply("", response_metadata={"finish_reason": "length"})
    model = ScriptedChatModel(messages=iter([reply]))

    result = await plan_tests(model, _target(), _context())

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.PLANNER
    assert result.code is AgentErrorCode.OUTPUT_TRUNCATED


async def test_plan_tests_truncated_via_finish_reason_max_tokens_uppercase() -> None:
    reply = text_reply("partial", response_metadata={"finish_reason": "MAX_TOKENS"})
    model = ScriptedChatModel(messages=iter([reply]))

    result = await plan_tests(model, _target(), _context())

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.PLANNER
    assert result.code is AgentErrorCode.OUTPUT_TRUNCATED


async def test_plan_tests_no_plan_on_plain_text_reply() -> None:
    text = "I think you should test load() with mockk."
    model = ScriptedChatModel(messages=iter([text_reply(text)]))

    result = await plan_tests(model, _target(), _context())

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.PLANNER
    assert result.code is AgentErrorCode.NO_PLAN
    assert result.model_output == text


async def test_plan_tests_invalid_plan_on_schema_error() -> None:
    bad_payload = plan_data(test_class_name="NotEndingProperly")
    model = ScriptedChatModel(messages=iter([tool_call_reply(CodePatchPlan, bad_payload)]))

    result = await plan_tests(model, _target(), _context())

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.PLANNER
    assert result.code is AgentErrorCode.INVALID_PLAN
    assert result.model_output is not None
    assert "NotEndingProperly" in result.model_output


async def test_plan_tests_inconsistent_plan_reports_plan_issues() -> None:
    inconsistent_payload = plan_data(
        test_cases=[case_data(function_under_test="doesNotExist", mocks=[])]
    )
    model = ScriptedChatModel(messages=iter([tool_call_reply(CodePatchPlan, inconsistent_payload)]))

    result = await plan_tests(model, _target(), _context())

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.PLANNER
    assert result.code is AgentErrorCode.INCONSISTENT_PLAN
    assert any(issue.code is PlanIssueCode.UNKNOWN_FUNCTION for issue in result.plan_issues)
    assert result.model_output is not None
    assert "doesNotExist" in result.model_output


async def test_plan_tests_invalid_tool_call_json_returns_invalid_plan() -> None:
    reply = AIMessage(
        content="",
        invalid_tool_calls=[
            {
                "name": "CodePatchPlan",
                "args": '{"kind": "gen',
                "id": "call_bad",
                "error": "Invalid JSON",
                "type": "invalid_tool_call",
            }
        ],
    )
    model = ScriptedChatModel(messages=iter([reply]))

    result = await plan_tests(model, _target(), _context())

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.PLANNER
    assert result.code is AgentErrorCode.INVALID_PLAN
    assert result.model_output is not None
    assert json.loads(result.model_output)[0]["args"] == '{"kind": "gen'


async def test_plan_tests_block_list_content_extracts_plain_text() -> None:
    reply = AIMessage(
        content=[{"type": "text", "text": "plain explanation without tool"}],
    )
    model = ScriptedChatModel(messages=iter([reply]))

    result = await plan_tests(model, _target(), _context())

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.PLANNER
    assert result.code is AgentErrorCode.NO_PLAN
    assert result.model_output == "plain explanation without tool"


async def test_plan_tests_empty_content_with_json_schema_parse_error_returns_no_plan() -> None:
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

    result = await plan_tests(model, _target(), _context())

    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.PLANNER
    assert result.code is AgentErrorCode.NO_PLAN
