import re
from pathlib import Path
from types import MappingProxyType

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from gradle_healer.core.schemas import ModuleKind, SourceLocation
from gradle_healer.core.state import (
    ERROR_CODE_STAGES,
    AgentError,
    AgentErrorCode,
    AgentStage,
    AgentState,
    AgentStateUpdate,
    FileRollbackOutcome,
    GeneratedTest,
    RollbackBackend,
    RollbackResult,
    TargetLocation,
    TouchedFile,
)
from gradle_healer.core.validation import PlanIssue, PlanIssueCode
from tests.core.user_view_model import SOURCE_FILE, TEST_FILE


def _sample_issue() -> PlanIssue:
    return PlanIssue(
        code=PlanIssueCode.UNKNOWN_FUNCTION,
        path="test_cases[0].function_under_test",
        message="'refresh' is not a function or state property of UserViewModel",
    )


def _sample_location(line: int = 1) -> SourceLocation:
    return SourceLocation(file=SOURCE_FILE, line=line, column=1)


# --- Code-to-stage mapping table ---


def test_error_code_stages_covers_every_error_code_exactly_once() -> None:
    assert isinstance(ERROR_CODE_STAGES, MappingProxyType)
    assert set(ERROR_CODE_STAGES) == set(AgentErrorCode)
    for code, stages in ERROR_CODE_STAGES.items():
        if code is AgentErrorCode.OUTPUT_TRUNCATED:
            assert stages == frozenset({AgentStage.PLANNER, AgentStage.CODER, AgentStage.REFLECTOR})
        else:
            assert len(stages) == 1


def test_verifier_and_fallback_have_no_error_codes() -> None:
    assert all(AgentStage.VERIFIER not in stages for stages in ERROR_CODE_STAGES.values())
    assert all(AgentStage.FALLBACK not in stages for stages in ERROR_CODE_STAGES.values())


# --- AgentError: valid and invalid cases ---


@pytest.mark.parametrize(
    ("code", "stage"),
    [(code, stage) for code, stages in ERROR_CODE_STAGES.items() for stage in sorted(stages)],
)
def test_agent_error_accepts_every_mapped_code_and_stage(
    code: AgentErrorCode, stage: AgentStage
) -> None:
    issues = [_sample_issue()] if code is AgentErrorCode.INCONSISTENT_PLAN else []
    error = AgentError(
        stage=stage,
        code=code,
        message="stage failed",
        plan_issues=issues,
    )

    restored = AgentError.model_validate_json(error.model_dump_json())

    assert restored == error


@pytest.mark.parametrize(
    ("code", "wrong_stage"),
    [
        (code, stage)
        for code, allowed in ERROR_CODE_STAGES.items()
        for stage in AgentStage
        if stage not in allowed
    ],
)
def test_agent_error_rejects_mismatched_stage(
    code: AgentErrorCode, wrong_stage: AgentStage
) -> None:
    issues = [_sample_issue()] if code is AgentErrorCode.INCONSISTENT_PLAN else []
    with pytest.raises(ValidationError, match="belongs to stage"):
        AgentError(
            stage=wrong_stage,
            code=code,
            message="stage failed",
            plan_issues=issues,
        )


def test_agent_error_rejects_plan_issues_when_not_inconsistent_plan() -> None:
    with pytest.raises(
        ValidationError, match="plan_issues is only allowed when code is 'inconsistent_plan'"
    ):
        AgentError(
            stage=AgentStage.PLANNER,
            code=AgentErrorCode.NO_PLAN,
            message="no plan returned",
            plan_issues=[_sample_issue()],
        )


def test_agent_error_requires_plan_issues_for_inconsistent_plan() -> None:
    with pytest.raises(
        ValidationError, match="code 'inconsistent_plan' requires at least one PlanIssue"
    ):
        AgentError(
            stage=AgentStage.PLANNER,
            code=AgentErrorCode.INCONSISTENT_PLAN,
            message="plan inconsistent with context",
            plan_issues=[],
        )


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"message": ""}, "at least 1 character"),
        ({"message": "x" * 501}, "at most 500 characters"),
        ({"locations": [_sample_location(i) for i in range(1, 12)]}, "at most 10 items"),
        (
            {
                "code": AgentErrorCode.INCONSISTENT_PLAN,
                "plan_issues": [_sample_issue() for _ in range(21)],
            },
            "at most 20 items",
        ),
        ({"model_output": "x" * 20_001}, "at most 20000 characters"),
        ({"extra_key": 1}, "Extra inputs are not permitted"),
    ],
)
def test_agent_error_field_limits(overrides: dict[str, object], message: str) -> None:
    payload: dict[str, object] = {
        "stage": AgentStage.PLANNER,
        "code": AgentErrorCode.NO_PLAN,
        "message": "no plan",
        **overrides,
    }
    with pytest.raises(ValidationError, match=re.escape(message)):
        AgentError.model_validate(payload)


# --- TargetLocation: valid, invalid, and test_task ---


@pytest.mark.parametrize(
    ("module", "module_kind", "source_file", "test_source_root", "expected_task"),
    [
        (
            ":core",
            ModuleKind.JVM,
            SOURCE_FILE,
            "core/src/test/kotlin",
            ":core:test",
        ),
        (
            ":core",
            ModuleKind.ANDROID,
            "core/src/main/java/com/example/sandbox/UserViewModel.kt",
            "core/src/test/java",
            ":core:testDebugUnitTest",
        ),
        (
            ":",
            ModuleKind.JVM,
            "src/main/kotlin/com/example/sandbox/UserViewModel.kt",
            "src/test/kotlin",
            ":test",
        ),
        (
            ":",
            ModuleKind.ANDROID,
            "src/main/kotlin/com/example/sandbox/UserViewModel.kt",
            "src/test/java",
            ":testDebugUnitTest",
        ),
        (
            ":features:login",
            ModuleKind.ANDROID,
            "modules/login-impl/src/main/kotlin/com/example/LoginViewModel.kt",
            "modules/login-impl/src/test/kotlin",
            ":features:login:testDebugUnitTest",
        ),
    ],
    ids=["jvm-submodule", "android-submodule", "jvm-root", "android-root", "custom-project-dir"],
)
def test_target_location_valid_and_test_task(
    module: str,
    module_kind: ModuleKind,
    source_file: str,
    test_source_root: str,
    expected_task: str,
) -> None:
    target = TargetLocation(
        module=module,
        module_kind=module_kind,
        source_file=source_file,
        test_source_root=test_source_root,
    )

    assert target.test_task == expected_task
    assert "test_task" not in target.model_dump()
    assert TargetLocation.model_validate_json(target.model_dump_json()) == target


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"module": "core"}, "String should match pattern"),
        ({"source_file": TEST_FILE}, "'src/main/' directory"),
        ({"source_file": "/abs/src/main/kotlin/Foo.kt"}, "relative to the project root"),
        ({"test_source_root": "/abs/src/test/kotlin"}, "relative to the project root"),
        ({"test_source_root": "core\\src\\test\\kotlin"}, "'/' separators"),
        ({"test_source_root": "core/src/test/../test/kotlin"}, "'..' segments"),
        ({"test_source_root": "core/src/androidTest/kotlin"}, "androidTest"),
        (
            {"test_source_root": "core/src/test/groovy"},
            "must end with 'src/test/kotlin' or 'src/test/java'",
        ),
        (
            {"test_source_root": "core/src/main/kotlin"},
            "must end with 'src/test/kotlin' or 'src/test/java'",
        ),
        (
            {"test_source_root": "test/kotlin"},
            "must end with 'src/test/kotlin' or 'src/test/java'",
        ),
        (
            {"test_source_root": "app/src/test/kotlin"},
            "same module directory as source_file: expected 'core', found 'app'",
        ),
        (
            {"test_source_root": "src/test/kotlin"},
            "same module directory as source_file: expected 'core', found the project root",
        ),
        ({"extra_key": 1}, "Extra inputs are not permitted"),
    ],
)
def test_target_location_rejects_invalid(overrides: dict[str, object], message: str) -> None:
    payload: dict[str, object] = {
        "module": ":core",
        "module_kind": "jvm",
        "source_file": SOURCE_FILE,
        "test_source_root": "core/src/test/kotlin",
        **overrides,
    }
    with pytest.raises(ValidationError, match=re.escape(message)):
        TargetLocation.model_validate(payload)


# --- GeneratedTest: valid and invalid cases ---


def test_generated_test_valid_and_round_trip() -> None:
    generated = GeneratedTest(path=TEST_FILE, content="package com.example.sandbox\n")

    assert GeneratedTest.model_validate_json(generated.model_dump_json()) == generated


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"path": SOURCE_FILE}, "'src/test/' directory"),
        ({"path": "core/src/androidTest/kotlin/FooTest.kt"}, "androidTest"),
        ({"path": "/abs/src/test/kotlin/FooTest.kt"}, "relative to the project root"),
        ({"path": "core/src/test/java/FooTest.java"}, "Kotlin '.kt' file"),
        ({"content": ""}, "at least 1 character"),
        ({"content": "x" * 100_001}, "at most 100000 characters"),
        ({"extra_key": 1}, "Extra inputs are not permitted"),
    ],
)
def test_generated_test_rejects_invalid(overrides: dict[str, object], message: str) -> None:
    payload: dict[str, object] = {
        "path": TEST_FILE,
        "content": "package com.example.sandbox\n",
        **overrides,
    }
    with pytest.raises(ValidationError, match=re.escape(message)):
        GeneratedTest.model_validate(payload)


# --- TouchedFile, FileRollbackOutcome, and RollbackResult ---


def test_touched_file_and_rollback_models_round_trip() -> None:
    touched = TouchedFile(path=TEST_FILE, created=True)
    assert TouchedFile.model_validate_json(touched.model_dump_json()) == touched

    outcome = FileRollbackOutcome(path=TEST_FILE, backend=RollbackBackend.FILESYSTEM, restored=True)
    assert FileRollbackOutcome.model_validate_json(outcome.model_dump_json()) == outcome

    rollback = RollbackResult(files=[outcome])
    assert rollback.all_restored is True
    assert "all_restored" not in rollback.model_dump()
    assert RollbackResult.model_validate_json(rollback.model_dump_json()) == rollback

    partial = RollbackResult(
        files=[
            outcome,
            FileRollbackOutcome(
                path=SOURCE_FILE,
                backend=RollbackBackend.GIT,
                restored=False,
                detail="git checkout failed",
            ),
        ]
    )
    assert partial.all_restored is False


@pytest.mark.parametrize(
    "bad_path",
    [
        "/abs/path/Foo.kt",
        "C:/repo/Foo.kt",
        "core/../Foo.kt",
        "core\\src\\Foo.kt",
    ],
)
def test_touched_file_and_rollback_outcome_reject_unsafe_paths(bad_path: str) -> None:
    with pytest.raises(ValidationError):
        TouchedFile(path=bad_path, created=True)
    with pytest.raises(ValidationError):
        FileRollbackOutcome(path=bad_path, backend=RollbackBackend.NONE, restored=False)


def test_rollback_result_rejects_duplicate_paths_and_extra_fields() -> None:
    outcome = FileRollbackOutcome(path=TEST_FILE, backend=RollbackBackend.FILESYSTEM, restored=True)
    with pytest.raises(ValidationError, match="files paths must be unique"):
        RollbackResult(files=[outcome, outcome])
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        TouchedFile.model_validate({"path": TEST_FILE, "created": True, "extra": 1})
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        FileRollbackOutcome.model_validate(
            {
                "path": TEST_FILE,
                "backend": RollbackBackend.GIT,
                "restored": True,
                "extra": 1,
            }
        )
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        RollbackResult.model_validate({"files": [], "extra": 1})


# --- Schema descriptions and TypedDicts ---


@pytest.mark.parametrize(
    "model",
    [
        AgentError,
        TargetLocation,
        GeneratedTest,
        TouchedFile,
        FileRollbackOutcome,
        RollbackResult,
    ],
)
def test_state_models_document_every_field(model: type[BaseModel]) -> None:
    schema = model.model_json_schema()

    assert schema.get("description")
    assert all(field.description for field in model.model_fields.values())


@pytest.mark.parametrize("enum", [AgentStage, AgentErrorCode, RollbackBackend])
def test_state_enums_have_schema_description(enum: type) -> None:
    assert TypeAdapter(enum).json_schema().get("description")


def test_agent_state_and_update_keys() -> None:
    state: AgentState = {"project_dir": Path("/tmp/project"), "target_file": SOURCE_FILE}
    update: AgentStateUpdate = {
        "error": AgentError(
            stage=AgentStage.INGESTION,
            code=AgentErrorCode.TARGET_NOT_FOUND,
            message="not found",
        )
    }

    assert state["target_file"] == SOURCE_FILE
    assert update["error"].code is AgentErrorCode.TARGET_NOT_FOUND
    assert AgentState.__required_keys__ == frozenset({"project_dir", "target_file"})
    assert AgentState.__optional_keys__ == frozenset(AgentStateUpdate.__optional_keys__)
