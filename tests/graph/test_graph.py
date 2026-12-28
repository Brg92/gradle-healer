"""Offline unit tests for the Sprint 2 LangGraph pipeline (D13, D18, D19, D20, D21)."""

import inspect
import shutil
import warnings
from enum import StrEnum
from pathlib import Path

import pytest
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel

from gradle_healer.core import schemas, state, validation
from gradle_healer.core.config import ConfigurationError, Settings
from gradle_healer.core.schemas import (
    BuildResult,
    CodePatchPlan,
    CompilationError,
    FailureKind,
    SourceLocation,
)
from gradle_healer.core.state import AgentError, AgentErrorCode, AgentStage
from gradle_healer.graph import AgentDeps, build_graph, create_agent_deps, run_agent
from gradle_healer.graph.builder import _ALLOWED_MSGPACK_MODULES
from tests.core.user_view_model import SANDBOX, SOURCE_FILE, TEST_FILE, case_data, plan_data
from tests.fakes import FakeBuildChecker, ScriptedChatModel, make_green_build, tool_call_reply
from tests.fakes.chat_model import text_reply


def _copy_sandbox(tmp_path: Path) -> Path:
    dest = tmp_path / "sandbox-jvm"
    shutil.copytree(SANDBOX, dest, ignore=shutil.ignore_patterns("build", ".gradle", ".kotlin"))
    return dest


def _valid_kotlin_for_plan(plan_dict: dict[str, object]) -> str:
    plan = CodePatchPlan.model_validate(plan_dict)
    methods = "\n\n".join(
        f"    @Test\n    fun `{case.name}`() {{\n    }}" for case in plan.test_cases
    )
    return (
        "package com.example.sandbox\n\n"
        "import org.junit.jupiter.api.Test\n\n"
        f"class {plan.test_class_name} {{\n{methods}\n}}\n"
    )


async def test_full_linear_happy_path(tmp_path: Path) -> None:
    project = _copy_sandbox(tmp_path)
    plan_payload = plan_data()
    kotlin_reply = f"```kotlin\n{_valid_kotlin_for_plan(plan_payload)}```\n"

    model = ScriptedChatModel(
        messages=iter([tool_call_reply(CodePatchPlan, plan_payload), text_reply(kotlin_reply)])
    )
    fake_build = FakeBuildChecker([make_green_build(task=":core:test")])
    deps = AgentDeps(model=model, build=fake_build, settings=Settings())

    final_state = await run_agent(project, SOURCE_FILE, deps=deps)

    assert "error" not in final_state
    assert final_state["target"].module == ":core"
    assert final_state["context"].class_name == "UserViewModel"
    assert final_state["plan"].test_class_name == "UserViewModelTest"
    assert final_state["generated_test"].path == TEST_FILE
    assert (project / TEST_FILE).is_file()
    assert final_state["build_result"].success is True
    assert len(model.calls) == 2
    assert len(fake_build.calls) == 1
    assert fake_build.calls[0].extra_args == ("--tests", "com.example.sandbox.UserViewModelTest")


async def test_checkpointer_round_trips_without_unregistered_type_warnings(tmp_path: Path) -> None:
    project = _copy_sandbox(tmp_path)
    plan_payload = plan_data()
    kotlin_reply = f"```kotlin\n{_valid_kotlin_for_plan(plan_payload)}```\n"

    model = ScriptedChatModel(
        messages=iter([tool_call_reply(CodePatchPlan, plan_payload), text_reply(kotlin_reply)])
    )
    fake_build = FakeBuildChecker([make_green_build(task=":core:test")])
    deps = AgentDeps(model=model, build=fake_build, settings=Settings())
    graph = build_graph()
    config: RunnableConfig = {"configurable": {"thread_id": "happy-d18"}}

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        final_state = await graph.ainvoke(
            {"project_dir": project, "target_file": SOURCE_FILE},
            config=config,
            context=deps,
        )
        snapshot = await graph.aget_state(config)

    assert snapshot.values == final_state
    assert not any("Deserializing unregistered type" in str(w.message) for w in caught)


async def test_checkpointer_round_trips_agent_error_with_plan_issues(tmp_path: Path) -> None:
    project = _copy_sandbox(tmp_path)
    inconsistent_payload = plan_data(
        test_cases=[case_data(function_under_test="doesNotExist", mocks=[])]
    )
    model = ScriptedChatModel(messages=iter([tool_call_reply(CodePatchPlan, inconsistent_payload)]))
    fake_build = FakeBuildChecker([])
    deps = AgentDeps(model=model, build=fake_build, settings=Settings())
    graph = build_graph()
    config: RunnableConfig = {"configurable": {"thread_id": "error-d18"}}

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        final_state = await graph.ainvoke(
            {"project_dir": project, "target_file": SOURCE_FILE},
            config=config,
            context=deps,
        )
        snapshot = await graph.aget_state(config)

    assert "error" in final_state
    assert final_state["error"].code is AgentErrorCode.INCONSISTENT_PLAN
    assert final_state["error"].plan_issues
    assert snapshot.values == final_state
    assert not any("Deserializing unregistered type" in str(w.message) for w in caught)


async def test_early_stop_at_ingestion(tmp_path: Path) -> None:
    empty_dir = tmp_path / "no-wrapper"
    empty_dir.mkdir()
    model = ScriptedChatModel(messages=iter([]))
    fake_build = FakeBuildChecker([])
    deps = AgentDeps(model=model, build=fake_build, settings=Settings())

    final_state = await run_agent(empty_dir, SOURCE_FILE, deps=deps)

    assert isinstance(final_state["error"], AgentError)
    assert final_state["error"].stage is AgentStage.INGESTION
    assert "context" not in final_state
    assert "plan" not in final_state
    assert "generated_test" not in final_state
    assert "build_result" not in final_state
    assert model.calls == []
    assert fake_build.calls == []


async def test_early_stop_at_analyzer(tmp_path: Path) -> None:
    project = _copy_sandbox(tmp_path)
    (project / SOURCE_FILE).write_text('package com.example.sandbox\nval s = "x" +\n', "utf-8")
    model = ScriptedChatModel(messages=iter([]))
    fake_build = FakeBuildChecker([])
    deps = AgentDeps(model=model, build=fake_build, settings=Settings())

    final_state = await run_agent(project, SOURCE_FILE, deps=deps)

    assert final_state["error"].stage is AgentStage.ANALYZER
    assert final_state["error"].code is AgentErrorCode.SOURCE_SYNTAX_ERROR
    assert "target" in final_state
    assert "context" not in final_state
    assert model.calls == []
    assert fake_build.calls == []


async def test_early_stop_at_planner(tmp_path: Path) -> None:
    project = _copy_sandbox(tmp_path)
    model = ScriptedChatModel(messages=iter([text_reply("No tool call here.")]))
    fake_build = FakeBuildChecker([])
    deps = AgentDeps(model=model, build=fake_build, settings=Settings())

    final_state = await run_agent(project, SOURCE_FILE, deps=deps)

    assert final_state["error"].stage is AgentStage.PLANNER
    assert final_state["error"].code is AgentErrorCode.NO_PLAN
    assert "context" in final_state
    assert "plan" not in final_state
    assert "generated_test" not in final_state
    assert "build_result" not in final_state
    assert len(model.calls) == 1
    assert fake_build.calls == []


async def test_early_stop_at_coder(tmp_path: Path) -> None:
    project = _copy_sandbox(tmp_path)
    plan_payload = plan_data()
    model = ScriptedChatModel(
        messages=iter(
            [tool_call_reply(CodePatchPlan, plan_payload), text_reply("Prose only, no fence.")]
        )
    )
    fake_build = FakeBuildChecker([])
    deps = AgentDeps(model=model, build=fake_build, settings=Settings())

    final_state = await run_agent(project, SOURCE_FILE, deps=deps)

    assert final_state["error"].stage is AgentStage.CODER
    assert final_state["error"].code is AgentErrorCode.NO_CODE_BLOCK
    assert "plan" in final_state
    assert "generated_test" not in final_state
    assert "build_result" not in final_state
    assert len(model.calls) == 2
    assert fake_build.calls == []


async def test_red_build_is_data_not_agent_error(tmp_path: Path) -> None:
    project = _copy_sandbox(tmp_path)
    plan_payload = plan_data()
    kotlin_reply = f"```kotlin\n{_valid_kotlin_for_plan(plan_payload)}```\n"
    red_result = BuildResult(
        task=":core:test",
        exit_code=1,
        timed_out=False,
        duration_seconds=1.1,
        failed_task=":core:compileTestKotlin",
        failure_kind=FailureKind.COMPILE_ERROR,
        errors=[
            CompilationError(
                location=SourceLocation(file=TEST_FILE, line=5, column=9),
                message="Unresolved reference: missingSymbol",
                is_primary=True,
            )
        ],
        stdout="",
        stderr="",
    )
    model = ScriptedChatModel(
        messages=iter([tool_call_reply(CodePatchPlan, plan_payload), text_reply(kotlin_reply)])
    )
    fake_build = FakeBuildChecker([red_result])
    deps = AgentDeps(model=model, build=fake_build, settings=Settings())

    final_state = await run_agent(project, SOURCE_FILE, deps=deps)

    assert "error" not in final_state
    assert final_state["build_result"].failure_kind is FailureKind.COMPILE_ERROR


def test_create_agent_deps_fails_fast_without_api_key() -> None:
    with pytest.raises(ConfigurationError, match="ANTHROPIC_API_KEY"):
        create_agent_deps({})


def test_allowed_msgpack_modules_covers_all_core_models_and_enums() -> None:
    registered = set(_ALLOWED_MSGPACK_MODULES)
    missing: list[tuple[str, str]] = []
    for module in (schemas, state, validation):
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if obj.__module__ != module.__name__:
                continue
            if issubclass(obj, (BaseModel, StrEnum)):
                entry = (obj.__module__, obj.__qualname__)
                if entry not in registered:
                    missing.append(entry)
    assert missing == [], f"Unregistered core types in _ALLOWED_MSGPACK_MODULES: {missing}"
