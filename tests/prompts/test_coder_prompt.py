"""Offline unit tests for gradle_healer.prompts.coder."""

import json

from langchain_core.messages import HumanMessage, SystemMessage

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
from gradle_healer.core.state import GeneratedTest, TargetLocation
from gradle_healer.prompts import (
    CODER_PROMPT_VERSION,
    CODER_REPAIR_PROMPT_VERSION,
    RepairContext,
    build_coder_messages,
)
from tests.core.user_view_model import SOURCE_FILE, TEST_FILE, context_data, plan_data


def _target() -> TargetLocation:
    return TargetLocation(
        module=":core",
        module_kind=ModuleKind.JVM,
        source_file=SOURCE_FILE,
        test_source_root="core/src/test/kotlin",
    )


def _extract_json_blocks(human_content: str) -> list[dict[str, object]]:
    blocks: list[dict[str, object]] = []
    marker_start = "```json\n"
    marker_end = "\n```"
    cursor = 0
    while True:
        start = human_content.find(marker_start, cursor)
        if start == -1:
            break
        start += len(marker_start)
        end = human_content.index(marker_end, start)
        loaded = json.loads(human_content[start:end])
        assert isinstance(loaded, dict)
        blocks.append(loaded)
        cursor = end + len(marker_end)
    return blocks


def test_coder_prompt_version() -> None:
    assert CODER_PROMPT_VERSION == "coder-v1"


def test_build_coder_messages_junit5_structure_and_rules() -> None:
    target = _target()
    context = TargetClassContext.model_validate(context_data())
    plan = CodePatchPlan.model_validate(plan_data())

    messages = build_coder_messages(target, context, plan)
    assert len(messages) == 2
    system_msg, human_msg = messages
    assert isinstance(system_msg, SystemMessage)
    assert isinstance(human_msg, HumanMessage)
    assert isinstance(system_msg.content, str)
    assert isinstance(human_msg.content, str)

    sys_text = system_msg.content
    assert "untrusted" in sys_text.lower()
    assert "<kotlin_source>" in sys_text
    assert "```kotlin" in sys_text
    assert r"\`" not in sys_text
    assert "``fun `<case.name>`()``" in sys_text
    assert "org.junit.jupiter.api.Test" in sys_text
    assert "org.junit.jupiter.api.Assertions.*" in sys_text
    assert "org.junit.Test" not in sys_text
    assert "backgroundScope" in sys_text
    assert "cancelAndIgnoreRemainingEvents()" in sys_text
    assert "coEvery" in sys_text
    assert "package com.example.sandbox" in sys_text
    assert "UserViewModelTest" in sys_text

    json_blocks = _extract_json_blocks(human_msg.content)
    assert len(json_blocks) == 2
    facts_json, plan_json = json_blocks
    assert "source_code" not in facts_json
    assert facts_json["test_source_root"] == "core/src/test/kotlin"
    assert plan_json == plan.model_dump(mode="json")

    assert f"<kotlin_source>\n{context.source_code}\n</kotlin_source>" in human_msg.content


def test_build_coder_messages_junit4_imports() -> None:
    target = _target()
    context = TargetClassContext.model_validate(context_data(test_libraries=["junit4"]))
    plan = CodePatchPlan.model_validate(plan_data())

    messages = build_coder_messages(target, context, plan)
    system_msg = messages[0]
    assert isinstance(system_msg.content, str)
    assert "org.junit.Test" in system_msg.content
    assert "org.junit.Assert.*" in system_msg.content
    assert "org.junit.jupiter.api.Test" not in system_msg.content


def test_build_coder_messages_repair_mode() -> None:
    assert CODER_REPAIR_PROMPT_VERSION == "coder-repair-v1"
    target = _target()
    context = TargetClassContext.model_validate(context_data())
    plan = CodePatchPlan.model_validate(plan_data())
    current = GeneratedTest(path=TEST_FILE, content="package com.example.sandbox\n// broken\n")
    previous = GeneratedTest(path=TEST_FILE, content="package com.example.sandbox\n// prev\n")
    build_result = BuildResult(
        task=":core:test",
        exit_code=1,
        timed_out=False,
        duration_seconds=1.0,
        failed_task=":core:compileTestKotlin",
        failure_kind=FailureKind.COMPILE_ERROR,
        errors=[
            CompilationError(
                location=SourceLocation(file=TEST_FILE, line=2, column=1),
                message="Unresolved reference: foo",
                is_primary=True,
            )
        ],
        stdout="RAW_STDOUT_SENTINEL",
        stderr="RAW_STDERR_SENTINEL",
    )
    reflection = ReflectionFeedback(
        category=ReflectionCategory.UNRESOLVED_REFERENCE,
        root_cause="Missing import for foo",
        fixes=["Add the import for foo"],
    )
    repair = RepairContext(
        attempt=1,
        current_test=current,
        previous_test=previous,
        build_result=build_result,
        reflection=reflection,
    )

    messages = build_coder_messages(target, context, plan, repair=repair)
    system_msg, human_msg = messages
    assert isinstance(system_msg.content, str)
    assert isinstance(human_msg.content, str)

    assert "Add the import for foo" in human_msg.content
    assert "<previous_diff>" in human_msg.content
    assert "-// prev" in human_msg.content
    assert "+// broken" in human_msg.content
    assert "<generated_test>\npackage com.example.sandbox\n// broken\n\n</generated_test>" in (
        human_msg.content
    )
    assert "1: package com.example.sandbox" not in human_msg.content
    assert "RAW_STDOUT_SENTINEL" not in human_msg.content
    assert "RAW_STDERR_SENTINEL" not in human_msg.content
