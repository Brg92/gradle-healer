"""Offline unit tests for gradle_healer.generation.coder."""

import sys
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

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
    TouchedFile,
)
from gradle_healer.generation import RepairContext, generate_test_file
from tests.core.user_view_model import SOURCE_FILE, context_data, plan_data
from tests.fakes import ScriptedChatModel, text_reply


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


def _valid_kotlin(plan: CodePatchPlan, *, package: str = "com.example.sandbox") -> str:
    methods = "\n\n".join(
        f"    @Test\n    fun `{case.name}`() {{\n    }}" for case in plan.test_cases
    )
    return (
        f"package {package}\n\n"
        f"import org.junit.jupiter.api.Test\n\n"
        f"class {plan.test_class_name} {{\n{methods}\n}}\n"
    )


def _assert_coder_error(result: GeneratedTest | AgentError, code: AgentErrorCode) -> AgentError:
    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.CODER
    assert result.code is code
    return result


# --- Happy paths ---


@pytest.mark.parametrize("fence_tag", ["kotlin", "kt"])
async def test_generate_test_file_happy_path(tmp_path: Path, fence_tag: str) -> None:
    plan = _plan()
    kotlin_code = _valid_kotlin(plan)
    reply_text = f"Here is the test file:\n\n```{fence_tag}\n{kotlin_code}```\n"
    model = ScriptedChatModel(messages=iter([text_reply(reply_text)]))

    result = await generate_test_file(tmp_path, model, _target(), _context(), plan)

    assert isinstance(result, GeneratedTest)
    assert result.path == plan.test_file
    assert result.content == kotlin_code
    dest = tmp_path / plan.test_file
    assert dest.is_file()
    assert dest.read_text(encoding="utf-8") == kotlin_code
    assert len(model.calls) == 1
    assert isinstance(model.calls[0][0], SystemMessage)
    assert isinstance(model.calls[0][1], HumanMessage)


async def test_generate_test_file_block_list_content(tmp_path: Path) -> None:
    plan = _plan()
    kotlin_code = _valid_kotlin(plan)
    reply = AIMessage(
        content=[{"type": "text", "text": f"```kotlin\n{kotlin_code}```"}],
    )
    model = ScriptedChatModel(messages=iter([reply]))

    result = await generate_test_file(tmp_path, model, _target(), _context(), plan)

    assert isinstance(result, GeneratedTest)
    assert result.content == kotlin_code
    assert (tmp_path / plan.test_file).read_text(encoding="utf-8") == kotlin_code


async def test_generate_test_file_allows_body_syntax_error_for_verifier(tmp_path: Path) -> None:
    plan = _plan()
    methods = "\n\n".join(
        f"    @Test\n    fun `{case.name}`() {{\n        val broken = 1 +\n    }}"
        for case in plan.test_cases
    )
    kotlin_code = f"package com.example.sandbox\n\nclass {plan.test_class_name} {{\n{methods}\n}}\n"
    model = ScriptedChatModel(messages=iter([text_reply(f"```kotlin\n{kotlin_code}```")]))

    result = await generate_test_file(tmp_path, model, _target(), _context(), plan)

    assert isinstance(result, GeneratedTest)
    assert (tmp_path / plan.test_file).is_file()


# --- Truncation and fence extraction errors ---


@pytest.mark.parametrize(
    "metadata",
    [
        {"stop_reason": "max_tokens"},
        {"finish_reason": "length"},
        {"finish_reason": "MAX_TOKENS"},
    ],
)
async def test_output_truncated_wins_over_unclosed_fence(
    tmp_path: Path, metadata: dict[str, object]
) -> None:
    plan = _plan()
    reply = text_reply("```kotlin\npackage com.example.sandbox\n", response_metadata=metadata)
    model = ScriptedChatModel(messages=iter([reply]))

    err = _assert_coder_error(
        await generate_test_file(tmp_path, model, _target(), _context(), plan),
        AgentErrorCode.OUTPUT_TRUNCATED,
    )
    assert err.model_output is not None
    assert not (tmp_path / plan.test_file).exists()


@pytest.mark.parametrize(
    "reply_text",
    [
        "Here is an explanation without any code block.",
        "```\npackage com.example.sandbox\n```\n",
        "```kotlin\npackage com.example.sandbox\n",
    ],
)
async def test_no_code_block_writes_nothing(tmp_path: Path, reply_text: str) -> None:
    plan = _plan()
    model = ScriptedChatModel(messages=iter([text_reply(reply_text)]))

    _assert_coder_error(
        await generate_test_file(tmp_path, model, _target(), _context(), plan),
        AgentErrorCode.NO_CODE_BLOCK,
    )
    assert not (tmp_path / plan.test_file).exists()


async def test_ambiguous_code_block_writes_nothing(tmp_path: Path) -> None:
    plan = _plan()
    code = _valid_kotlin(plan)
    reply_text = f"```kotlin\n{code}```\n\nAlternative:\n```kt\n{code}```\n"
    model = ScriptedChatModel(messages=iter([text_reply(reply_text)]))

    _assert_coder_error(
        await generate_test_file(tmp_path, model, _target(), _context(), plan),
        AgentErrorCode.AMBIGUOUS_CODE_BLOCK,
    )
    assert not (tmp_path / plan.test_file).exists()


async def test_ambiguous_code_block_with_trailing_unclosed_fence(tmp_path: Path) -> None:
    plan = _plan()
    code = _valid_kotlin(plan)
    reply_text = f"```kotlin\n{code}```\n\nDraft:\n```kotlin\npackage com.example.sandbox\n"
    model = ScriptedChatModel(messages=iter([text_reply(reply_text)]))

    _assert_coder_error(
        await generate_test_file(tmp_path, model, _target(), _context(), plan),
        AgentErrorCode.AMBIGUOUS_CODE_BLOCK,
    )
    assert not (tmp_path / plan.test_file).exists()


# --- D23 structural mismatch checks ---


async def test_code_mismatch_wrong_package(tmp_path: Path) -> None:
    plan = _plan()
    code = _valid_kotlin(plan, package="com.example.wrong")
    model = ScriptedChatModel(messages=iter([text_reply(f"```kotlin\n{code}```")]))

    err = _assert_coder_error(
        await generate_test_file(tmp_path, model, _target(), _context(), plan),
        AgentErrorCode.CODE_MISMATCH,
    )
    assert "package" in err.message.lower()
    assert not (tmp_path / plan.test_file).exists()


@pytest.mark.parametrize(
    "class_header",
    [
        "class WrongTest",
        "private class UserViewModelTest",
        "abstract class UserViewModelTest",
    ],
)
async def test_code_mismatch_missing_or_private_class(tmp_path: Path, class_header: str) -> None:
    plan = _plan()
    methods = "\n".join(f"    @Test fun `{case.name}`() {{}}" for case in plan.test_cases)
    code = f"package com.example.sandbox\n\n{class_header} {{\n{methods}\n}}\n"
    model = ScriptedChatModel(messages=iter([text_reply(f"```kotlin\n{code}```")]))

    _assert_coder_error(
        await generate_test_file(tmp_path, model, _target(), _context(), plan),
        AgentErrorCode.CODE_MISMATCH,
    )
    assert not (tmp_path / plan.test_file).exists()


async def test_code_mismatch_private_test_method(tmp_path: Path) -> None:
    plan = _plan()
    kept = plan.test_cases[:-1]
    last = plan.test_cases[-1]
    methods = "\n".join(f"    @Test fun `{case.name}`() {{}}" for case in kept)
    code = (
        f"package com.example.sandbox\n\n"
        f"class {plan.test_class_name} {{\n{methods}\n"
        f"    @Test private fun `{last.name}`() {{}}\n}}\n"
    )
    model = ScriptedChatModel(messages=iter([text_reply(f"```kotlin\n{code}```")]))

    err = _assert_coder_error(
        await generate_test_file(tmp_path, model, _target(), _context(), plan),
        AgentErrorCode.CODE_MISMATCH,
    )
    assert last.name in err.message
    assert not (tmp_path / plan.test_file).exists()


async def test_code_mismatch_method_without_test_annotation(tmp_path: Path) -> None:
    plan = _plan()
    kept = plan.test_cases[:-1]
    last = plan.test_cases[-1]
    methods = "\n".join(f"    @Test fun `{case.name}`() {{}}" for case in kept)
    code = (
        f"package com.example.sandbox\n\n"
        f"class {plan.test_class_name} {{\n{methods}\n"
        f"    fun `{last.name}`() {{}}\n}}\n"
    )
    model = ScriptedChatModel(messages=iter([text_reply(f"```kotlin\n{code}```")]))

    err = _assert_coder_error(
        await generate_test_file(tmp_path, model, _target(), _context(), plan),
        AgentErrorCode.CODE_MISMATCH,
    )
    assert "@Test" in err.message
    assert last.name in err.message
    assert not (tmp_path / plan.test_file).exists()


async def test_generate_test_file_accepts_qualified_test_annotations(tmp_path: Path) -> None:
    plan = _plan()
    annotations = ["@org.junit.Test(timeout = 100L)", "@org.junit.jupiter.api.Test"]
    methods = "\n\n".join(
        f"    {annotations[i % 2]}\n    fun `{case.name}`() {{}}"
        for i, case in enumerate(plan.test_cases)
    )
    code = f"package com.example.sandbox\n\nclass {plan.test_class_name} {{\n{methods}\n}}\n"
    model = ScriptedChatModel(messages=iter([text_reply(f"```kotlin\n{code}```")]))

    result = await generate_test_file(tmp_path, model, _target(), _context(), plan)

    assert isinstance(result, GeneratedTest)
    assert (tmp_path / plan.test_file).is_file()


async def test_code_mismatch_missing_or_unbackticked_method(tmp_path: Path) -> None:
    plan = _plan()
    kept = plan.test_cases[:-1]
    methods = "\n".join(f"    @Test fun `{case.name}`() {{}}" for case in kept)
    # Last planned case ("state starts as Loading") written as camelCase instead of backticked.
    code = (
        f"package com.example.sandbox\n\n"
        f"class {plan.test_class_name} {{\n{methods}\n"
        f"    @Test fun stateStartsAsLoading() {{}}\n}}\n"
    )
    model = ScriptedChatModel(messages=iter([text_reply(f"```kotlin\n{code}```")]))

    err = _assert_coder_error(
        await generate_test_file(tmp_path, model, _target(), _context(), plan),
        AgentErrorCode.CODE_MISMATCH,
    )
    assert "state starts as Loading" in err.message
    assert not (tmp_path / plan.test_file).exists()


# --- Pre-flight overwrite & path safety ---


async def test_test_file_exists_fails_before_calling_llm(tmp_path: Path) -> None:
    plan = _plan()
    dest = tmp_path / plan.test_file
    dest.parent.mkdir(parents=True)
    original = "// existing user test\n"
    dest.write_text(original, encoding="utf-8", newline="\n")

    model = ScriptedChatModel(messages=iter([text_reply("should not be called")]))
    _assert_coder_error(
        await generate_test_file(tmp_path, model, _target(), _context(), plan),
        AgentErrorCode.TEST_FILE_EXISTS,
    )
    assert model.calls == []
    assert dest.read_text(encoding="utf-8") == original


async def test_unsafe_path_outside_test_source_root_fails_before_llm(tmp_path: Path) -> None:
    plan = CodePatchPlan.model_validate(
        plan_data(test_file="core/src/test/java/com/example/sandbox/UserViewModelTest.kt")
    )
    model = ScriptedChatModel(messages=iter([text_reply("should not be called")]))

    _assert_coder_error(
        await generate_test_file(tmp_path, model, _target(), _context(), plan),
        AgentErrorCode.UNSAFE_PATH,
    )
    assert model.calls == []
    assert not (tmp_path / plan.test_file).exists()


async def test_unsafe_path_symlinked_ancestor_outside_root(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    link = project / "core" / "src" / "test" / "kotlin"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if sys.platform == "win32":
            pytest.skip(f"Symlink creation unavailable on Windows: {exc}")
        raise

    plan = _plan()
    model = ScriptedChatModel(messages=iter([text_reply("should not be called")]))

    _assert_coder_error(
        await generate_test_file(project, model, _target(), _context(), plan),
        AgentErrorCode.UNSAFE_PATH,
    )
    assert model.calls == []
    assert list(outside.rglob("*")) == []


# --- Repair mode & tracked atomic overwrite ---


def _repair_context(plan: CodePatchPlan, current_content: str) -> RepairContext:
    build_result = BuildResult(
        task=":core:test",
        exit_code=1,
        timed_out=False,
        duration_seconds=1.0,
        failed_task=":core:compileTestKotlin",
        failure_kind=FailureKind.COMPILE_ERROR,
        errors=[
            CompilationError(
                location=SourceLocation(file=plan.test_file, line=2, column=1),
                message="Unresolved reference: foo",
                is_primary=True,
            )
        ],
        stdout="",
        stderr="",
    )
    reflection = ReflectionFeedback(
        category=ReflectionCategory.UNRESOLVED_REFERENCE,
        root_cause="Missing foo import",
        fixes=["Remove invalid foo call"],
    )
    return RepairContext(
        attempt=1,
        current_test=GeneratedTest(path=plan.test_file, content=current_content),
        build_result=build_result,
        reflection=reflection,
    )


async def test_repair_mode_atomically_overwrites_tracked_file(tmp_path: Path) -> None:
    plan = _plan()
    dest = tmp_path / plan.test_file
    dest.parent.mkdir(parents=True)
    old_code = "// broken draft\n"
    dest.write_text(old_code, encoding="utf-8", newline="\n")

    repaired_code = _valid_kotlin(plan)
    model = ScriptedChatModel(messages=iter([text_reply(f"```kotlin\n{repaired_code}```")]))
    repair = _repair_context(plan, old_code)

    result = await generate_test_file(
        tmp_path,
        model,
        _target(),
        _context(),
        plan,
        repair=repair,
        touched_files=[TouchedFile(path=plan.test_file, created=True)],
    )

    assert isinstance(result, GeneratedTest)
    assert result.content == repaired_code
    assert dest.read_text(encoding="utf-8") == repaired_code
    assert list(dest.parent.glob("*.tmp")) == []


async def test_repair_mode_rejects_untracked_existing_file_before_llm(tmp_path: Path) -> None:
    plan = _plan()
    dest = tmp_path / plan.test_file
    dest.parent.mkdir(parents=True)
    original = "// user owned test\n"
    dest.write_text(original, encoding="utf-8", newline="\n")

    model = ScriptedChatModel(messages=iter([text_reply("should not be called")]))
    repair = _repair_context(plan, original)

    _assert_coder_error(
        await generate_test_file(
            tmp_path,
            model,
            _target(),
            _context(),
            plan,
            repair=repair,
            touched_files=[],
        ),
        AgentErrorCode.TEST_FILE_EXISTS,
    )
    assert model.calls == []
    assert dest.read_text(encoding="utf-8") == original


async def test_repair_mode_failure_preserves_existing_file_and_leaves_no_tmp(
    tmp_path: Path,
) -> None:
    plan = _plan()
    dest = tmp_path / plan.test_file
    dest.parent.mkdir(parents=True)
    previous = "// previous valid-shape attempt\n"
    dest.write_text(previous, encoding="utf-8", newline="\n")

    bad_code = "package com.example.wrong\nclass WrongTest {}\n"
    model = ScriptedChatModel(messages=iter([text_reply(f"```kotlin\n{bad_code}```")]))
    repair = _repair_context(plan, previous)

    _assert_coder_error(
        await generate_test_file(
            tmp_path,
            model,
            _target(),
            _context(),
            plan,
            repair=repair,
            touched_files=[TouchedFile(path=plan.test_file, created=True)],
        ),
        AgentErrorCode.CODE_MISMATCH,
    )
    assert dest.read_text(encoding="utf-8") == previous
    assert list(dest.parent.glob("*.tmp")) == []


async def test_repair_mode_rejects_symlink_destination_even_if_tracked(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    outside_file = tmp_path / "outside.kt"
    outside_file.write_text("// outside\n", encoding="utf-8", newline="\n")

    plan = _plan()
    dest = project / plan.test_file
    dest.parent.mkdir(parents=True)
    try:
        dest.symlink_to(outside_file)
    except OSError as exc:
        if sys.platform == "win32":
            pytest.skip(f"Symlink creation unavailable on Windows: {exc}")
        raise

    model = ScriptedChatModel(messages=iter([text_reply("should not be called")]))
    repair = _repair_context(plan, "// old\n")

    _assert_coder_error(
        await generate_test_file(
            project,
            model,
            _target(),
            _context(),
            plan,
            repair=repair,
            touched_files=[TouchedFile(path=plan.test_file, created=True)],
        ),
        AgentErrorCode.UNSAFE_PATH,
    )
    assert model.calls == []
    assert outside_file.read_text(encoding="utf-8") == "// outside\n"
