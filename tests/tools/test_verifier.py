"""Offline unit tests for BuildChecker, verify_tests, and FakeBuildChecker."""

from pathlib import Path

import pytest

from gradle_healer.core.schemas import (
    BuildResult,
    CodePatchPlan,
    CompilationError,
    FailedTestError,
    FailureKind,
    ModuleKind,
    SourceLocation,
    TargetClassContext,
)
from gradle_healer.core.state import TargetLocation
from gradle_healer.tools.build_check import BuildChecker, check_build, verify_tests
from gradle_healer.tools.gradle_runner import WRAPPER_NAME, run_gradle
from tests.core.user_view_model import SOURCE_FILE, context_data, plan_data
from tests.fakes import FakeBuildChecker, RecordedBuildCall, make_green_build


def _context() -> TargetClassContext:
    return TargetClassContext.model_validate(context_data())


def _plan() -> CodePatchPlan:
    return CodePatchPlan.model_validate(plan_data())


def test_real_and_fake_satisfy_build_checker_protocol() -> None:
    checker_real: BuildChecker = check_build
    checker_fake: BuildChecker = FakeBuildChecker([])
    assert callable(checker_real)
    assert callable(checker_fake)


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
            SOURCE_FILE,
            "core/src/test/kotlin",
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
            "src/test/kotlin",
            ":testDebugUnitTest",
        ),
    ],
)
async def test_verify_tests_routes_task_and_filter(
    tmp_path: Path,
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
    expected_result = make_green_build(task=expected_task)
    fake = FakeBuildChecker([expected_result])

    result = await verify_tests(
        fake,
        project_dir=tmp_path,
        target=target,
        context=_context(),
        plan=_plan(),
        timeout_seconds=120.0,
    )

    assert result == expected_result
    assert fake.calls == [
        RecordedBuildCall(
            project_dir=tmp_path,
            task=expected_task,
            target_package="com.example.sandbox",
            timeout_seconds=120.0,
            extra_args=("--tests", "com.example.sandbox.UserViewModelTest"),
        )
    ]


async def test_runner_whitelist_accepts_tests_filter(tmp_path: Path) -> None:
    outcome = await run_gradle(
        tmp_path,
        ":core:test",
        timeout_seconds=5.0,
        extra_args=("--tests", "com.example.sandbox.UserViewModelTest"),
    )
    assert outcome.exit_code is None
    assert outcome.launch_error is not None
    assert WRAPPER_NAME in outcome.launch_error


@pytest.mark.parametrize(
    "scripted_result",
    [
        make_green_build(task=":core:test"),
        BuildResult(
            task=":core:test",
            exit_code=1,
            timed_out=False,
            duration_seconds=1.2,
            failed_task=":core:compileTestKotlin",
            failure_kind=FailureKind.COMPILE_ERROR,
            errors=[
                CompilationError(
                    location=SourceLocation(
                        file="core/src/test/kotlin/com/example/sandbox/UserViewModelTest.kt",
                        line=12,
                        column=5,
                    ),
                    message="Unresolved reference: foo",
                    is_primary=True,
                )
            ],
            stdout="",
            stderr="",
        ),
        BuildResult(
            task=":core:test",
            exit_code=1,
            timed_out=False,
            duration_seconds=2.4,
            failed_task=":core:test",
            failure_kind=FailureKind.TEST_FAILURE,
            errors=[
                FailedTestError(
                    test_class="com.example.sandbox.UserViewModelTest",
                    test_method="load emits Success when the use case returns a user",
                    exception_type="org.opentest4j.AssertionFailedError",
                    message="expected: <Success> but was: <Loading>",
                    expected="Success",
                    actual="Loading",
                    is_primary=True,
                )
            ],
            stdout="",
            stderr="",
        ),
        BuildResult(
            task=":core:test",
            exit_code=None,
            timed_out=True,
            duration_seconds=600.0,
            failed_task=None,
            failure_kind=FailureKind.TIMEOUT,
            summary="Gradle invocation timed out",
            stdout="",
            stderr="",
        ),
        BuildResult(
            task=":core:test",
            exit_code=None,
            timed_out=False,
            duration_seconds=0.0,
            failed_task=None,
            failure_kind=FailureKind.INFRASTRUCTURE,
            summary="gradlew not found in project directory",
            stdout="",
            stderr="",
        ),
    ],
)
async def test_verify_tests_returns_all_outcomes_as_data(
    tmp_path: Path,
    scripted_result: BuildResult,
) -> None:
    target = TargetLocation(
        module=":core",
        module_kind=ModuleKind.JVM,
        source_file=SOURCE_FILE,
        test_source_root="core/src/test/kotlin",
    )
    fake = FakeBuildChecker([scripted_result])

    result = await verify_tests(
        fake,
        project_dir=tmp_path,
        target=target,
        context=_context(),
        plan=_plan(),
        timeout_seconds=600.0,
    )

    assert isinstance(result, BuildResult)
    assert result == scripted_result
