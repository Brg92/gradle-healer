"""Offline unit tests for gradle_healer.analysis.ingestion."""

import sys
from pathlib import Path

import pytest

from gradle_healer.analysis.ingestion import ingest_target
from gradle_healer.core.schemas import PATH_MAX_CHARS, ModuleKind
from gradle_healer.core.state import AgentError, AgentErrorCode, AgentStage, TargetLocation
from gradle_healer.tools.gradle_runner import WRAPPER_NAME

SANDBOX_JVM = Path(__file__).resolve().parents[2] / "evals" / "fixtures" / "sandbox-jvm"


def _write_file(path: Path, content: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _make_project(
    tmp_path: Path,
    *,
    settings: str | None = 'include(":core")\n',
    wrapper: bool = True,
    catalog: str | None = None,
) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    if wrapper:
        _write_file(tmp_path / WRAPPER_NAME, "")
    if settings is not None:
        _write_file(tmp_path / "settings.gradle.kts", settings)
    if catalog is not None:
        _write_file(tmp_path / "gradle" / "libs.versions.toml", catalog)
    return tmp_path


def _assert_error(result: TargetLocation | AgentError, code: AgentErrorCode) -> AgentError:
    assert isinstance(result, AgentError)
    assert result.stage is AgentStage.INGESTION
    assert result.code is code
    return result


# --- Bundled sandbox ---


async def test_ingest_bundled_sandbox_jvm() -> None:
    target_rel = "core/src/main/kotlin/com/example/sandbox/UserViewModel.kt"
    result = await ingest_target(SANDBOX_JVM, target_rel)

    assert result == TargetLocation(
        module=":core",
        module_kind=ModuleKind.JVM,
        source_file=target_rel,
        test_source_root="core/src/test/kotlin",
    )
    assert result.test_task == ":core:test"


# --- Module resolution ---


async def test_root_single_module_project(tmp_path: Path) -> None:
    project = _make_project(tmp_path, settings=None)
    target = "src/main/kotlin/com/example/App.kt"
    _write_file(project / "build.gradle.kts", 'plugins { kotlin("jvm") }\n')
    _write_file(project / target, "package com.example\nclass App\n")

    result = await ingest_target(project, target)

    assert result == TargetLocation(
        module=":",
        module_kind=ModuleKind.JVM,
        source_file=target,
        test_source_root="src/test/kotlin",
    )
    assert result.test_task == ":test"


async def test_multi_arg_include_and_nested_module(tmp_path: Path) -> None:
    project = _make_project(tmp_path, settings='include(":a", ":b:c")\n')
    target = "b/c/src/main/kotlin/com/example/Feature.kt"
    _write_file(project / "b" / "c" / "build.gradle.kts", 'plugins { kotlin("jvm") }\n')
    _write_file(project / target, "package com.example\nclass Feature\n")

    result = await ingest_target(project, target)

    assert isinstance(result, TargetLocation)
    assert result.module == ":b:c"
    assert result.module_kind is ModuleKind.JVM
    assert result.test_source_root == "b/c/src/test/kotlin"


async def test_include_without_leading_colon(tmp_path: Path) -> None:
    project = _make_project(tmp_path, settings='include("core")\n')
    target = "core/src/main/kotlin/com/example/Core.kt"
    _write_file(project / "core" / "build.gradle.kts", 'plugins { kotlin("jvm") }\n')
    _write_file(project / target, "package com.example\nclass Core\n")

    result = await ingest_target(project, target)

    assert isinstance(result, TargetLocation)
    assert result.module == ":core"


async def test_custom_project_dir_override(tmp_path: Path) -> None:
    settings = (
        'include(":features:login")\n'
        'project(":features:login").projectDir = file("modules/login-impl")\n'
    )
    project = _make_project(tmp_path, settings=settings)
    target = "modules/login-impl/src/main/kotlin/com/example/Login.kt"
    _write_file(
        project / "modules" / "login-impl" / "build.gradle.kts",
        'plugins { id("com.android.library") }\n',
    )
    _write_file(project / target, "package com.example\nclass Login\n")

    result = await ingest_target(project, target)

    assert isinstance(result, TargetLocation)
    assert result.module == ":features:login"
    assert result.module_kind is ModuleKind.ANDROID
    assert result.test_source_root == "modules/login-impl/src/test/kotlin"
    assert result.test_task == ":features:login:testDebugUnitTest"


async def test_comments_and_interpolations_are_ignored(tmp_path: Path) -> None:
    settings = (
        '// include(":ghost")\n'
        '/* include(":block") */\n'
        'val name = "dyn"\n'
        'include(":$name")\n'
        'include(":${name}")\n'
        'include(":core")\n'
    )
    build = (
        "plugins {\n"
        '    kotlin("jvm")\n'
        '    // id("com.android.library")\n'
        '    /* id("com.android.application") */\n'
        "}\n"
        '// android { namespace = "com.example" }\n'
    )
    project = _make_project(tmp_path, settings=settings)
    target = "core/src/main/kotlin/com/example/Core.kt"
    _write_file(project / "core" / "build.gradle.kts", build)
    _write_file(project / target, "class Core\n")

    result = await ingest_target(project, target)

    assert isinstance(result, TargetLocation)
    assert result.module == ":core"
    assert result.module_kind is ModuleKind.JVM

    ghost_target = "ghost/src/main/kotlin/com/example/Ghost.kt"
    _write_file(project / "ghost" / "build.gradle.kts", 'plugins { kotlin("jvm") }\n')
    _write_file(project / ghost_target, "class Ghost\n")
    _assert_error(await ingest_target(project, ghost_target), AgentErrorCode.MODULE_NOT_FOUND)


# --- ModuleKind detection ---


@pytest.mark.parametrize(
    ("build_script", "catalog"),
    [
        ('plugins { id("com.android.library") }\n', None),
        ('plugins { kotlin("android") }\n', None),
        ('apply(plugin = "com.android.application")\n', None),
        (
            "plugins { alias(libs.plugins.android.library) }\n",
            '[plugins]\nandroid-library = { id = "com.android.library", version = "8.7.0" }\n',
        ),
        (
            "plugins { alias(libs.plugins.android.app) }\n",
            '[plugins]\nandroid_app = { id = "com.android.application", version = "8.7.0" }\n',
        ),
        (
            'plugins { id("app.android.feature") }\nandroid {\n    namespace = "com.example"\n}\n',
            None,
        ),
        ('plugins { id("com.android.library") version "8.7.0" }\n', None),
        ('plugins { id("com.android.library") /* ver */ version "8.7.0" }\n', None),
        ('apply(plugin /* c */ = "com.android.application")\n', None),
        ('plugins { kotlin("android") version "2.0.20" }\n', None),
        ('plugins { id("com.android.library").version("8.7.0") }\n', None),
        (
            "plugins { alias(libs.plugins.android.lib) }\n",
            '[plugins]\nandroid-lib = "com.android.library:8.7.0"\n',
        ),
    ],
)
async def test_android_module_detection(
    tmp_path: Path, build_script: str, catalog: str | None
) -> None:
    project = _make_project(tmp_path, catalog=catalog)
    target = "core/src/main/kotlin/com/example/Screen.kt"
    _write_file(project / "core" / "build.gradle.kts", build_script)
    _write_file(project / target, "class Screen\n")

    result = await ingest_target(project, target)

    assert isinstance(result, TargetLocation)
    assert result.module_kind is ModuleKind.ANDROID
    assert result.test_task == ":core:testDebugUnitTest"


@pytest.mark.parametrize(
    ("build_script", "catalog"),
    [
        (
            'plugins {\n    id("com.android.application") version "8.7.0" apply false\n'
            '    kotlin("jvm")\n}\n',
            None,
        ),
        (
            "plugins {\n"
            "    alias(libs.plugins.android.library) apply false\n"
            '    kotlin("jvm")\n}\n',
            '[plugins]\nandroid-library = { id = "com.android.library", version = "8.7.0" }\n',
        ),
        (
            'plugins {\n    id("com.android.library").version("8.7.0").apply(false)\n'
            '    kotlin("jvm")\n}\n',
            None,
        ),
    ],
)
async def test_unapplied_android_plugin_stays_jvm(
    tmp_path: Path, build_script: str, catalog: str | None
) -> None:
    project = _make_project(tmp_path, catalog=catalog)
    target = "core/src/main/kotlin/com/example/Core.kt"
    _write_file(project / "core" / "build.gradle.kts", build_script)
    _write_file(project / target, "class Core\n")

    result = await ingest_target(project, target)

    assert isinstance(result, TargetLocation)
    assert result.module_kind is ModuleKind.JVM
    assert result.test_task == ":core:test"


async def test_invalid_version_catalog_falls_back_gracefully(tmp_path: Path) -> None:
    project = _make_project(tmp_path, catalog="[plugins\nbroken = {\n")
    target = "core/src/main/kotlin/com/example/Core.kt"
    _write_file(
        project / "core" / "build.gradle.kts",
        "plugins { alias(libs.plugins.android.library) }\n",
    )
    _write_file(project / target, "class Core\n")

    result = await ingest_target(project, target)

    assert isinstance(result, TargetLocation)
    assert result.module_kind is ModuleKind.JVM


# --- test_source_root precedence (D25) ---


@pytest.mark.parametrize(
    ("create_kotlin", "create_java", "expected_root"),
    [
        (True, False, "core/src/test/kotlin"),
        (False, True, "core/src/test/java"),
        (True, True, "core/src/test/kotlin"),
        (False, False, "core/src/test/kotlin"),
    ],
)
async def test_source_root_precedence(
    tmp_path: Path,
    create_kotlin: bool,
    create_java: bool,
    expected_root: str,
) -> None:
    project = _make_project(tmp_path)
    target = "core/src/main/kotlin/com/example/Core.kt"
    _write_file(project / "core" / "build.gradle.kts", 'plugins { kotlin("jvm") }\n')
    _write_file(project / target, "class Core\n")
    if create_kotlin:
        (project / "core" / "src" / "test" / "kotlin").mkdir(parents=True)
    if create_java:
        (project / "core" / "src" / "test" / "java").mkdir(parents=True)

    result = await ingest_target(project, target)

    assert isinstance(result, TargetLocation)
    assert result.test_source_root == expected_root


# --- Error cases ---


async def test_missing_wrapper_returns_no_gradle_wrapper(tmp_path: Path) -> None:
    project = _make_project(tmp_path, wrapper=False)
    err = _assert_error(
        await ingest_target(project, "core/src/main/kotlin/A.kt"),
        AgentErrorCode.NO_GRADLE_WRAPPER,
    )
    assert WRAPPER_NAME in err.message


async def test_missing_project_dir_returns_no_gradle_wrapper(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    _assert_error(
        await ingest_target(missing, "core/src/main/kotlin/A.kt"),
        AgentErrorCode.NO_GRADLE_WRAPPER,
    )


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "core/src/main/kotlin/Missing.kt",
        "/abs/path/A.kt",
        "C:/abs/src/main/kotlin/A.kt",
        "C:/project/core/src/main/kotlin/A.kt",
        "core/../core/src/main/kotlin/A.kt",
        "core\\src\\main\\kotlin\\A.kt",
        "a" * (PATH_MAX_CHARS + 1),
    ],
)
async def test_invalid_or_missing_target_returns_target_not_found(
    tmp_path: Path, bad_path: str
) -> None:
    project = _make_project(tmp_path)
    _assert_error(await ingest_target(project, bad_path), AgentErrorCode.TARGET_NOT_FOUND)


async def test_absolute_posix_path_to_existing_file_returns_target_not_found(
    tmp_path: Path,
) -> None:
    project = _make_project(tmp_path)
    target_file = project / "core" / "src" / "main" / "kotlin" / "A.kt"
    _write_file(target_file, "class A\n")
    abs_posix = f"{project.resolve().as_posix()}/core/src/main/kotlin/A.kt"

    _assert_error(await ingest_target(project, abs_posix), AgentErrorCode.TARGET_NOT_FOUND)


async def test_drive_prefixed_project_dir_override_is_ignored(tmp_path: Path) -> None:
    settings = 'include(":core")\nproject(":core").projectDir = file("C:/outside")\n'
    project = _make_project(tmp_path, settings=settings)
    target = "core/src/main/kotlin/com/example/Core.kt"
    _write_file(project / "core" / "build.gradle.kts", 'plugins { kotlin("jvm") }\n')
    _write_file(project / target, "class Core\n")

    result = await ingest_target(project, target)

    assert isinstance(result, TargetLocation)
    assert result.module == ":core"


async def test_symlinked_test_java_dir_outside_root_is_ignored(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project")
    target = "core/src/main/kotlin/com/example/Core.kt"
    _write_file(project / "core" / "build.gradle.kts", 'plugins { kotlin("jvm") }\n')
    _write_file(project / target, "class Core\n")

    outside_dir = tmp_path / "outside-java-tests"
    outside_dir.mkdir(parents=True)
    link = project / "core" / "src" / "test" / "java"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside_dir, target_is_directory=True)
    except OSError as exc:
        if sys.platform == "win32":
            pytest.skip(f"Symlink creation unavailable on Windows: {exc}")
        raise

    result = await ingest_target(project, target)

    assert isinstance(result, TargetLocation)
    assert result.test_source_root == "core/src/test/kotlin"


async def test_directory_target_returns_target_not_found(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    (project / "core" / "src" / "main" / "kotlin").mkdir(parents=True)
    _assert_error(
        await ingest_target(project, "core/src/main/kotlin"),
        AgentErrorCode.TARGET_NOT_FOUND,
    )


async def test_symlink_escape_returns_target_not_found(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project")
    outside = _write_file(tmp_path / "outside.kt", "class Outside\n")
    link = project / "core" / "src" / "main" / "kotlin" / "Escape.kt"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside)
    except OSError as exc:
        if sys.platform == "win32":
            pytest.skip(f"Symlink creation unavailable on Windows: {exc}")
        raise

    _assert_error(
        await ingest_target(project, "core/src/main/kotlin/Escape.kt"),
        AgentErrorCode.TARGET_NOT_FOUND,
    )


@pytest.mark.parametrize(
    "non_main_path",
    [
        "core/src/test/kotlin/com/example/CoreTest.kt",
        "core/src/androidTest/kotlin/com/example/CoreAndroidTest.kt",
        "core/src/main/java/com/example/Legacy.java",
        "core/README.md",
        "core/other/Script.kt",
    ],
)
async def test_non_main_source_returns_not_main_source(tmp_path: Path, non_main_path: str) -> None:
    project = _make_project(tmp_path)
    _write_file(project / non_main_path, "content\n")

    _assert_error(await ingest_target(project, non_main_path), AgentErrorCode.NOT_MAIN_SOURCE)


async def test_missing_build_gradle_kts_returns_module_not_found(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    target = "core/src/main/kotlin/com/example/Core.kt"
    _write_file(project / target, "class Core\n")

    _assert_error(await ingest_target(project, target), AgentErrorCode.MODULE_NOT_FOUND)


async def test_groovy_build_gradle_returns_module_not_found(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    target = "core/src/main/kotlin/com/example/Core.kt"
    _write_file(project / "core" / "build.gradle", "plugins { id 'java' }\n")
    _write_file(project / target, "class Core\n")

    _assert_error(await ingest_target(project, target), AgentErrorCode.MODULE_NOT_FOUND)


async def test_submodule_missing_settings_returns_module_not_found(tmp_path: Path) -> None:
    project = _make_project(tmp_path, settings=None)
    target = "core/src/main/kotlin/com/example/Core.kt"
    _write_file(project / "core" / "build.gradle.kts", 'plugins { kotlin("jvm") }\n')
    _write_file(project / target, "class Core\n")

    _assert_error(await ingest_target(project, target), AgentErrorCode.MODULE_NOT_FOUND)


async def test_submodule_not_included_in_settings_returns_module_not_found(tmp_path: Path) -> None:
    project = _make_project(tmp_path, settings='include(":other")\n')
    target = "core/src/main/kotlin/com/example/Core.kt"
    _write_file(project / "core" / "build.gradle.kts", 'plugins { kotlin("jvm") }\n')
    _write_file(project / target, "class Core\n")

    _assert_error(await ingest_target(project, target), AgentErrorCode.MODULE_NOT_FOUND)


async def test_ambiguous_module_dir_returns_module_not_found(tmp_path: Path) -> None:
    settings = (
        'include(":a", ":b")\n'
        'project(":a").projectDir = file("shared")\n'
        'project(":b").projectDir = file("shared")\n'
    )
    project = _make_project(tmp_path, settings=settings)
    target = "shared/src/main/kotlin/com/example/Shared.kt"
    _write_file(project / "shared" / "build.gradle.kts", 'plugins { kotlin("jvm") }\n')
    _write_file(project / target, "class Shared\n")

    _assert_error(await ingest_target(project, target), AgentErrorCode.MODULE_NOT_FOUND)
