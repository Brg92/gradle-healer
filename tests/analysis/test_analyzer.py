"""Offline unit tests for gradle_healer.analysis.analyzer."""

from dataclasses import dataclass
from pathlib import Path

import pytest

from gradle_healer.analysis import analyze_target, ingest_target
from gradle_healer.core import schemas
from gradle_healer.core.schemas import (
    ClassKind,
    CodePatchPlan,
    FunctionSignature,
    ModuleKind,
    Parameter,
    PropertySignature,
    TargetClassContext,
)
from gradle_healer.core.state import AgentError, AgentErrorCode, AgentStage, TargetLocation
from gradle_healer.core.validation import validate_plan_against_context
from gradle_healer.tools.gradle_runner import WRAPPER_NAME
from tests.core.user_view_model import plan_data

SANDBOX_JVM = Path(__file__).resolve().parents[2] / "evals" / "fixtures" / "sandbox-jvm"


@dataclass(frozen=True, slots=True)
class _ProjectFixture:
    root: Path
    target: TargetLocation


def _write_file(path: Path, content: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _make_project(
    tmp_path: Path,
    *,
    target_source: str,
    target_rel: str = "core/src/main/kotlin/com/example/Sample.kt",
    build_gradle: str = 'plugins { kotlin("jvm") }\n',
    catalog: str | None = None,
) -> _ProjectFixture:
    _write_file(tmp_path / WRAPPER_NAME, "")
    _write_file(tmp_path / "settings.gradle.kts", 'include(":core")\n')
    _write_file(tmp_path / "core" / "build.gradle.kts", build_gradle)
    if catalog is not None:
        _write_file(tmp_path / "gradle" / "libs.versions.toml", catalog)
    _write_file(tmp_path / target_rel, target_source)
    target = TargetLocation(
        module=":core",
        module_kind=ModuleKind.JVM,
        source_file=target_rel,
        test_source_root="core/src/test/kotlin",
    )
    return _ProjectFixture(root=tmp_path, target=target)


def _assert_error(result: TargetClassContext | AgentError, code: AgentErrorCode) -> AgentError:
    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.ANALYZER
    assert result.code is code
    return result


# --- Bundled sandbox end-to-end ---


async def test_analyze_bundled_sandbox_user_view_model() -> None:
    target_rel = "core/src/main/kotlin/com/example/sandbox/UserViewModel.kt"
    ingested = await ingest_target(SANDBOX_JVM, target_rel)
    assert isinstance(ingested, TargetLocation)

    context = await analyze_target(SANDBOX_JVM, ingested)
    assert isinstance(context, TargetClassContext)

    assert context.module == ":core"
    assert context.module_kind is ModuleKind.JVM
    assert context.source_file == target_rel
    assert context.package == "com.example.sandbox"
    assert context.class_name == "UserViewModel"
    assert context.class_kind is ClassKind.CLASS
    assert context.source_code == (SANDBOX_JVM / target_rel).read_text(encoding="utf-8")
    assert context.constructor_params == [
        Parameter(name="getUser", type="GetUserUseCase"),
        Parameter(name="scope", type="CoroutineScope"),
    ]
    assert context.functions == [
        FunctionSignature(
            name="load",
            parameters=[Parameter(name="id", type="String")],
            return_type="Unit",
            is_suspend=False,
            returns_flow=False,
        )
    ]
    assert context.state_properties == [
        PropertySignature(name="state", type="StateFlow<UiState>", is_flow=True)
    ]
    assert context.existing_test_file is None
    assert set(context.test_libraries) == {
        schemas.TestLibrary.JUNIT5,
        schemas.TestLibrary.MOCKK,
        schemas.TestLibrary.KOTLINX_COROUTINES_TEST,
        schemas.TestLibrary.TURBINE,
    }

    by_name = {rt.name: rt for rt in context.related_types}
    assert "com.example.sandbox.GetUserUseCase" in by_name
    assert "com.example.sandbox.UiState" in by_name
    assert "com.example.sandbox.User" in by_name

    ui_state_decl = by_name["com.example.sandbox.UiState"].declaration
    assert "Loading" in ui_state_decl
    assert "Success(val user: User)" in ui_state_decl
    assert "Error(val message: String)" in ui_state_decl

    use_case_decl = by_name["com.example.sandbox.GetUserUseCase"].declaration
    assert "suspend operator fun invoke(id: String): User" in use_case_decl
    assert "fun observe(id: String): Flow<User>" in use_case_decl
    assert "require(" not in use_case_decl
    assert "flow {" not in use_case_decl

    plan = CodePatchPlan.model_validate(plan_data())
    assert validate_plan_against_context(plan, context) == []


async def test_analyze_bundled_sandbox_get_user_use_case() -> None:
    target_rel = "core/src/main/kotlin/com/example/sandbox/GetUserUseCase.kt"
    ingested = await ingest_target(SANDBOX_JVM, target_rel)
    assert isinstance(ingested, TargetLocation)

    context = await analyze_target(SANDBOX_JVM, ingested)
    assert isinstance(context, TargetClassContext)

    assert context.class_name == "GetUserUseCase"
    assert context.existing_test_file == (
        "core/src/test/kotlin/com/example/sandbox/GetUserUseCaseTest.kt"
    )
    assert context.functions == [
        FunctionSignature(
            name="invoke",
            parameters=[Parameter(name="id", type="String")],
            return_type="User",
            is_suspend=True,
            returns_flow=False,
        ),
        FunctionSignature(
            name="observe",
            parameters=[Parameter(name="id", type="String")],
            return_type="Flow<User>",
            is_suspend=False,
            returns_flow=True,
        ),
    ]


# --- ClassKind variants and private constructors ---


@pytest.mark.parametrize(
    ("declaration", "expected_kind", "expected_params", "expected_props"),
    [
        (
            "class Plain(private val dep: String)",
            ClassKind.CLASS,
            [Parameter(name="dep", type="String")],
            [],
        ),
        (
            "data class Item(val id: String, private val secret: Int)",
            ClassKind.DATA_CLASS,
            [Parameter(name="id", type="String"), Parameter(name="secret", type="Int")],
            [PropertySignature(name="id", type="String", is_flow=False)],
        ),
        (
            "object Singleton {\n    val answer: Int = 42\n}",
            ClassKind.OBJECT,
            [],
            [PropertySignature(name="answer", type="Int", is_flow=False)],
        ),
        (
            "abstract class Base(val name: String)",
            ClassKind.ABSTRACT_CLASS,
            [Parameter(name="name", type="String")],
            [PropertySignature(name="name", type="String", is_flow=False)],
        ),
        (
            "sealed class Result",
            ClassKind.ABSTRACT_CLASS,
            [],
            [],
        ),
        (
            "class HiddenCtor private constructor(val x: Int)",
            ClassKind.CLASS,
            [],
            [],
        ),
    ],
)
async def test_class_kind_and_constructor_variants(
    tmp_path: Path,
    declaration: str,
    expected_kind: ClassKind,
    expected_params: list[Parameter],
    expected_props: list[PropertySignature],
) -> None:
    fixture = _make_project(
        tmp_path,
        target_source=f"package com.example\n\n{declaration}\n",
    )
    context = await analyze_target(fixture.root, fixture.target)
    assert isinstance(context, TargetClassContext)
    assert context.class_kind is expected_kind
    assert context.constructor_params == expected_params
    assert context.state_properties == expected_props


# --- Visibility, companion object, extension functions, backticks ---


async def test_visibility_and_member_filtering(tmp_path: Path) -> None:
    src = """package com.example

class Sample {
    private val secret: String = "x"
    protected val subOnly: String = "y"
    internal val visibleInternal: String = "z"
    val visiblePublic: Int = 1

    private fun hidden() {}
    protected fun subFn() {}
    internal fun moduleFn(): Int = 1
    fun String.ext(): Int = length
    fun `spaced helper`() {}
    fun normal(value: Int) { }

    companion object {
        val compProp: Int = 1
        fun compFn() {}
    }
}
"""
    fixture = _make_project(tmp_path, target_source=src)
    context = await analyze_target(fixture.root, fixture.target)
    assert isinstance(context, TargetClassContext)

    assert [p.name for p in context.state_properties] == ["visibleInternal", "visiblePublic"]
    assert [f.name for f in context.functions] == ["moduleFn", "normal"]


# --- Decision D17 unknown types and Flow detection ---


async def test_unknown_types_and_flow_detection(tmp_path: Path) -> None:
    src = """package com.example

class Sample {
    val inferred = "hello"
    val flow: Flow<Int> = TODO()
    val stateFlow: StateFlow<String> = TODO()
    val sharedFlow: SharedFlow<Unit> = TODO()
    val nullableFlow: Flow<Int>? = null
    val factory: (String) -> kotlinx.coroutines.flow.Flow<Int> = TODO()
    val annotatedFlow: @JvmSuppressWildcards Flow<Int> = TODO()

    fun blockNoReturn(x: Int) { }
    fun exprNoReturn(x: Int) = x + 1
    fun returnsFlow(): StateFlow<Int> = stateFlow
    fun returnsNullableFlow(): Flow<Int>? = nullableFlow
    fun returnsFactory(): (String) -> kotlinx.coroutines.flow.Flow<Int> = factory
    fun returnsAnnotatedFlow(): @JvmSuppressWildcards Flow<Int> = annotatedFlow
}
"""
    fixture = _make_project(tmp_path, target_source=src)
    context = await analyze_target(fixture.root, fixture.target)
    assert isinstance(context, TargetClassContext)

    props = {p.name: p for p in context.state_properties}
    assert props["inferred"] == PropertySignature(name="inferred", type=None, is_flow=None)
    assert props["flow"].is_flow is True
    assert props["stateFlow"].is_flow is True
    assert props["sharedFlow"].is_flow is True
    assert props["nullableFlow"].is_flow is False
    assert props["factory"].is_flow is False
    assert props["annotatedFlow"].is_flow is True

    funcs = {f.name: f for f in context.functions}
    assert funcs["blockNoReturn"].return_type == "Unit"
    assert funcs["blockNoReturn"].returns_flow is False
    assert funcs["exprNoReturn"].return_type is None
    assert funcs["exprNoReturn"].returns_flow is None
    assert funcs["returnsFlow"].returns_flow is True
    assert funcs["returnsNullableFlow"].returns_flow is False
    assert funcs["returnsFactory"].returns_flow is False
    assert funcs["returnsAnnotatedFlow"].returns_flow is True


# --- Top-level sealed subtypes in the same file ---


async def test_top_level_sealed_subtypes_and_one_hop_related_type(tmp_path: Path) -> None:
    fixture = _make_project(
        tmp_path,
        target_source=(
            "package com.example\n\nclass Sample {\n    val state: UiState = Loading\n}\n"
        ),
    )
    _write_file(
        fixture.root / "core" / "src" / "main" / "kotlin" / "com" / "example" / "UiState.kt",
        "package com.example\n\n"
        "sealed interface UiState\n\n"
        "data object Loading : UiState\n\n"
        "data class Success(val payload: Payload) : UiState\n",
    )
    _write_file(
        fixture.root / "core" / "src" / "main" / "kotlin" / "com" / "example" / "Payload.kt",
        "package com.example\n\ndata class Payload(val value: Int)\n",
    )

    context = await analyze_target(fixture.root, fixture.target)
    assert isinstance(context, TargetClassContext)

    by_name = {rt.name: rt for rt in context.related_types}
    assert "com.example.UiState" in by_name
    assert "com.example.Payload" in by_name
    ui_state_decl = by_name["com.example.UiState"].declaration
    assert "Loading" in ui_state_decl
    assert "Success(val payload: Payload)" in ui_state_decl


async def test_inline_comments_after_colons_are_skipped(tmp_path: Path) -> None:
    src = (
        "package com.example\n\n"
        "class Sample(private val repo: /* dep */ UserRepository) {\n"
        "    val stream: /* state */ Flow<User> = TODO()\n"
        "    fun load(): /* ret */ Flow<User> = stream\n"
        "}\n"
    )
    fixture = _make_project(tmp_path, target_source=src)
    _write_file(
        fixture.root / "core" / "src" / "main" / "kotlin" / "com" / "example" / "UserRepository.kt",
        "package com.example\n\ninterface UserRepository\n",
    )
    _write_file(
        fixture.root / "core" / "src" / "main" / "kotlin" / "com" / "example" / "User.kt",
        "package com.example\n\ndata class User(val id: String)\n",
    )

    context = await analyze_target(fixture.root, fixture.target)
    assert isinstance(context, TargetClassContext)
    assert context.constructor_params == [Parameter(name="repo", type="UserRepository")]
    assert context.state_properties == [
        PropertySignature(name="stream", type="Flow<User>", is_flow=True)
    ]
    assert context.functions == [
        FunctionSignature(
            name="load",
            parameters=[],
            return_type="Flow<User>",
            is_suspend=False,
            returns_flow=True,
        )
    ]
    related_names = {rt.name for rt in context.related_types}
    assert "com.example.UserRepository" in related_names
    assert "com.example.User" in related_names


async def test_private_nested_sealed_subtype_excluded_from_one_hop(tmp_path: Path) -> None:
    fixture = _make_project(
        tmp_path,
        target_source=("package com.example\n\nclass Sample {\n    val s: Box = TODO()\n}\n"),
    )
    _write_file(
        fixture.root / "core" / "src" / "main" / "kotlin" / "com" / "example" / "Box.kt",
        "package com.example\n\n"
        "sealed class Box {\n"
        "    data class PublicItem(val pub: PublicDep) : Box()\n"
        "    private data class SecretItem(val sec: SecretDep) : Box()\n"
        "}\n",
    )
    _write_file(
        fixture.root / "core" / "src" / "main" / "kotlin" / "com" / "example" / "PublicDep.kt",
        "package com.example\n\nclass PublicDep\n",
    )
    _write_file(
        fixture.root / "core" / "src" / "main" / "kotlin" / "com" / "example" / "SecretDep.kt",
        "package com.example\n\nclass SecretDep\n",
    )

    context = await analyze_target(fixture.root, fixture.target)
    assert isinstance(context, TargetClassContext)
    related_names = {rt.name for rt in context.related_types}
    assert "com.example.Box" in related_names
    assert "com.example.PublicDep" in related_names
    assert "com.example.SecretDep" not in related_names


# --- test_libraries detection ---


@pytest.mark.parametrize(
    ("build_gradle", "catalog", "expected"),
    [
        (
            "dependencies {\n"
            '    testImplementation("io.mockk:mockk:1.14.0")\n'
            '    testImplementation("app.cash.turbine:turbine:1.2.1")\n'
            '    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-test:1.11.0")\n'
            '    androidTestImplementation("junit:junit:4.13.2")\n'
            "}\n",
            None,
            [schemas.TestLibrary.MOCKK, schemas.TestLibrary.TURBINE],
        ),
        (
            "dependencies {\n"
            "    testImplementation(libs.bundles.unit.testing)\n"
            "}\n"
            "tasks.test { useJUnitPlatform() }\n",
            "[libraries]\n"
            'mockk = "io.mockk:mockk:1.14.0"\n'
            'coroutines-test = { module = "org.jetbrains.kotlinx:kotlinx-coroutines-test" }\n'
            'junit-jupiter = { group = "org.junit.jupiter", name = "junit-jupiter" }\n'
            "[bundles]\n"
            'unit-testing = ["mockk", "coroutines-test", "junit-jupiter"]\n',
            [
                schemas.TestLibrary.JUNIT5,
                schemas.TestLibrary.MOCKK,
                schemas.TestLibrary.KOTLINX_COROUTINES_TEST,
            ],
        ),
        (
            'dependencies { testImplementation(kotlin("test")) }\n'
            "tasks.test { useJUnitPlatform() }\n",
            None,
            [schemas.TestLibrary.JUNIT5],
        ),
        (
            'dependencies { testImplementation(kotlin("test")) }\n',
            None,
            [schemas.TestLibrary.JUNIT4],
        ),
        (
            "android {\n"
            "    testOptions {\n"
            "        unitTests.all { it.useJUnitPlatform() }\n"
            "    }\n"
            "}\n"
            "dependencies {\n"
            '    testImplementation(kotlin("test"))\n'
            '    testDebugImplementation("io.mockk:mockk:1.14.0")\n'
            "}\n",
            None,
            [schemas.TestLibrary.JUNIT5, schemas.TestLibrary.MOCKK],
        ),
    ],
)
async def test_detect_test_libraries(
    tmp_path: Path,
    build_gradle: str,
    catalog: str | None,
    expected: list[schemas.TestLibrary],
) -> None:
    fixture = _make_project(
        tmp_path,
        target_source="package com.example\nclass Sample\n",
        build_gradle=build_gradle,
        catalog=catalog,
    )
    context = await analyze_target(fixture.root, fixture.target)
    assert isinstance(context, TargetClassContext)
    assert context.test_libraries == expected


# --- Error cases ---


async def test_syntax_error_reports_utf8_character_column(tmp_path: Path) -> None:
    # "é" is 2 UTF-8 bytes, so the error at "+" has char column 14 vs byte column 16.
    src = 'package com.example\nval s = "éé" +\n'
    fixture = _make_project(tmp_path, target_source=src)
    err = _assert_error(
        await analyze_target(fixture.root, fixture.target), AgentErrorCode.SOURCE_SYNTAX_ERROR
    )
    assert err.locations
    loc = err.locations[0]
    assert loc.file == fixture.target.source_file
    assert loc.line == 2
    line = src.splitlines()[1]
    assert loc.column == line.index("+") + 1
    assert loc.column != len(line[: line.index("+")].encode("utf-8")) + 1


@pytest.mark.parametrize(
    "source",
    [
        "class NoPackage\n",
        "package com.example\ninterface OnlyInterface\n",
        "package com.example\nenum class OnlyEnum { A }\n",
        "package com.example\nprivate class OnlyPrivate\n",
        "package com.example\nclass First\nclass Second\n",
    ],
)
async def test_no_target_class_errors(tmp_path: Path, source: str) -> None:
    fixture = _make_project(tmp_path, target_source=source)
    _assert_error(
        await analyze_target(fixture.root, fixture.target), AgentErrorCode.NO_TARGET_CLASS
    )


async def test_source_too_large_single_class(tmp_path: Path) -> None:
    padding = " " * 20_100
    src = f'package com.example\nclass Sample {{\n    val big = "{padding}"\n}}\n'
    fixture = _make_project(tmp_path, target_source=src)
    _assert_error(
        await analyze_target(fixture.root, fixture.target), AgentErrorCode.SOURCE_TOO_LARGE
    )


async def test_large_multi_class_file_uses_target_excerpt(tmp_path: Path) -> None:
    huge_other = f'class Other {{\n    val big = "{"x" * 20_100}"\n}}\n'
    src = f"package com.example\n\n{huge_other}\nclass Sample {{\n    fun ping(): Int = 1\n}}\n"
    fixture = _make_project(tmp_path, target_source=src)

    context = await analyze_target(fixture.root, fixture.target)
    assert isinstance(context, TargetClassContext)
    assert context.class_name == "Sample"
    assert len(context.source_code) <= 20_000
    assert "package com.example" in context.source_code
    assert "class Sample" in context.source_code
    assert "class Other" not in context.source_code
