"""Offline unit tests for gradle_healer.prompts.reflector."""

from langchain_core.messages import HumanMessage, SystemMessage

from gradle_healer.core.schemas import (
    BuildResult,
    CodePatchPlan,
    CompilationError,
    FailureKind,
    ModuleKind,
    SourceLocation,
    TargetClassContext,
)
from gradle_healer.core.state import GeneratedTest, TargetLocation
from gradle_healer.prompts import REFLECTOR_PROMPT_VERSION, build_reflector_messages
from tests.core.user_view_model import SOURCE_FILE, TEST_FILE, context_data, plan_data


def _target() -> TargetLocation:
    return TargetLocation(
        module=":core",
        module_kind=ModuleKind.JVM,
        source_file=SOURCE_FILE,
        test_source_root="core/src/test/kotlin",
    )


def _failing_build() -> BuildResult:
    return BuildResult(
        task=":core:test",
        exit_code=1,
        timed_out=False,
        duration_seconds=1.5,
        failed_task=":core:compileTestKotlin",
        failure_kind=FailureKind.COMPILE_ERROR,
        errors=[
            CompilationError(
                location=SourceLocation(file=TEST_FILE, line=2, column=1),
                message="Unresolved reference: runTest",
                is_primary=True,
            )
        ],
        stdout="SENTINEL_RAW_STDOUT_MUST_NOT_LEAK",
        stderr="SENTINEL_RAW_STDERR_MUST_NOT_LEAK",
    )


def test_reflector_prompt_version() -> None:
    assert REFLECTOR_PROMPT_VERSION == "reflector-v1"


def test_build_reflector_messages_excludes_raw_logs_and_numbers_test_lines() -> None:
    context = TargetClassContext.model_validate(context_data())
    plan = CodePatchPlan.model_validate(plan_data())
    current = GeneratedTest(path=TEST_FILE, content="package com.example.sandbox\nclass T\n")

    messages = build_reflector_messages(
        _target(),
        context,
        plan,
        current,
        _failing_build(),
        previous_test=None,
        attempt=2,
    )

    assert len(messages) == 2
    system_msg, human_msg = messages
    assert isinstance(system_msg, SystemMessage)
    assert isinstance(human_msg, HumanMessage)
    assert isinstance(system_msg.content, str)
    assert isinstance(human_msg.content, str)

    for tag in ("<kotlin_source>", "<generated_test>", "<previous_diff>"):
        assert tag in system_msg.content
        assert tag in human_msg.content

    assert "untrusted" in system_msg.content.lower()
    assert "coEvery" in system_msg.content
    assert "cancelAndIgnoreRemainingEvents()" in system_msg.content
    assert "backgroundScope" in system_msg.content

    assert "attempt 2" in human_msg.content
    assert "1: package com.example.sandbox" in human_msg.content
    assert "2: class T" in human_msg.content
    assert "--- /dev/null" in human_msg.content
    assert f"+++ b/{TEST_FILE}" in human_msg.content

    combined = f"{system_msg.content}\n{human_msg.content}"
    assert "SENTINEL_RAW_STDOUT_MUST_NOT_LEAK" not in combined
    assert "SENTINEL_RAW_STDERR_MUST_NOT_LEAK" not in combined


def test_build_reflector_messages_diff_against_previous_test() -> None:
    context = TargetClassContext.model_validate(context_data())
    plan = CodePatchPlan.model_validate(plan_data())
    previous = GeneratedTest(path=TEST_FILE, content="package com.example.sandbox\n// old\n")
    current = GeneratedTest(path=TEST_FILE, content="package com.example.sandbox\n// new\n")

    messages = build_reflector_messages(
        _target(),
        context,
        plan,
        current,
        _failing_build(),
        previous_test=previous,
    )
    human_msg = messages[1]
    assert isinstance(human_msg.content, str)
    assert f"--- a/{TEST_FILE}" in human_msg.content
    assert f"+++ b/{TEST_FILE}" in human_msg.content
    assert "-// old" in human_msg.content
    assert "+// new" in human_msg.content
