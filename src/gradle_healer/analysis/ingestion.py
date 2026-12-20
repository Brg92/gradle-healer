"""Deterministic Ingestion stage: resolves a target Kotlin file to its Gradle TargetLocation.

All blocking filesystem, TOML, and tree-sitter-kotlin work runs off the event loop via
``asyncio.to_thread``. No Gradle process or LLM is invoked.
"""

import asyncio
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from tree_sitter import Language, Node, Parser
from tree_sitter_kotlin import language as kotlin_language

from gradle_healer.core.schemas import (
    GRADLE_MODULE_PATH_PATTERN,
    PATH_MAX_CHARS,
    ModuleKind,
    validate_relative_path,
    validate_source_path,
)
from gradle_healer.core.state import AgentError, AgentErrorCode, AgentStage, TargetLocation
from gradle_healer.core.validation import describe_dir, module_dir
from gradle_healer.tools.gradle_runner import WRAPPER_NAME

_MESSAGE_MAX_CHARS = 500
_ELLIPSIS = "…"
_MODULE_PATH_RE = re.compile(GRADLE_MODULE_PATH_PATTERN)
_KOTLIN_LANGUAGE = Language(kotlin_language())

_ANDROID_PLUGIN_IDS = frozenset(
    {
        "com.android.application",
        "com.android.library",
        "com.android.dynamic-feature",
        "com.android.test",
        "com.android.kotlin.multiplatform.library",
        "org.jetbrains.kotlin.android",
    }
)


@dataclass(frozen=True, slots=True)
class _ProjectDirOverride:
    module: str
    directory: str


def _error(code: AgentErrorCode, message: str) -> AgentError:
    if len(message) > _MESSAGE_MAX_CHARS:
        message = message[: _MESSAGE_MAX_CHARS - len(_ELLIPSIS)] + _ELLIPSIS
    return AgentError(stage=AgentStage.INGESTION, code=code, message=message)


def _is_confined_file(path: Path, project_root: Path) -> bool:
    resolved = path.resolve()
    return resolved.is_relative_to(project_root) and resolved.is_file()


def _is_confined_dir(path: Path, project_root: Path) -> bool:
    resolved = path.resolve()
    return resolved.is_relative_to(project_root) and resolved.is_dir()


def _parse_kotlin(source: bytes) -> Node:
    parser = Parser(_KOTLIN_LANGUAGE)
    return parser.parse(source).root_node


def _node_text(node: Node, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _extract_plain_string(node: Node, source: bytes) -> str | None:
    """Return the text of a plain Kotlin string literal, or None if interpolated."""
    if node.type != "string_literal":
        return None
    parts: list[str] = []
    for child in node.children:
        if child.type in ('"', '"""'):
            continue
        if child.type == "string_content":
            text = _node_text(child, source)
            if "$" in text:
                return None
            parts.append(text)
        else:
            # Rejects interpolation (${...}) and any unexpected child nodes.
            return None
    return "".join(parts)


def _call_name(call_node: Node, source: bytes) -> str | None:
    if call_node.type != "call_expression":
        return None
    callee = call_node.children[0] if call_node.children else None
    if callee is None or callee.type != "identifier":
        return None
    return _node_text(callee, source)


def _value_arguments(call_node: Node) -> list[Node]:
    for child in call_node.children:
        if child.type == "value_arguments":
            return [arg for arg in child.children if arg.type == "value_argument"]
    return []


def _annotated_lambda_body(call_node: Node) -> list[Node] | None:
    for child in call_node.children:
        if child.type == "annotated_lambda":
            for inner in child.children:
                if inner.type == "lambda_literal":
                    return list(inner.children)
    return None


def _single_string_arg(call_node: Node, source: bytes) -> str | None:
    args = _value_arguments(call_node)
    if len(args) != 1:
        return None
    arg = args[0]
    if len(arg.children) != 1:
        return None
    return _extract_plain_string(arg.children[0], source)


def _normalize_module_path(raw: str) -> str | None:
    candidate = raw if raw.startswith(":") else f":{raw}"
    if candidate == ":" or not _MODULE_PATH_RE.fullmatch(candidate):
        return None
    return candidate


def _normalize_project_dir(raw: str) -> str | None:
    if not raw or raw.startswith("/") or "\\" in raw or PureWindowsPath(raw).drive:
        return None
    posix = PurePosixPath(raw)
    if ".." in posix.parts:
        return None
    normalized = str(posix)
    if normalized in ("", "."):
        return None
    try:
        return validate_relative_path(normalized)
    except ValueError:
        return None


def _parse_project_dir_override(assignment_node: Node, source: bytes) -> _ProjectDirOverride | None:
    """Parse ``project(":a:b").projectDir = file("custom/dir")``."""
    left = assignment_node.child_by_field_name("left")
    right = assignment_node.child_by_field_name("right")
    if left is None or right is None:
        return None
    if left.type != "navigation_expression" or len(left.children) < 3:
        return None
    project_call, dot, member = left.children[0], left.children[1], left.children[2]
    if dot.type != "." or member.type != "identifier" or _node_text(member, source) != "projectDir":
        return None
    if _call_name(project_call, source) != "project":
        return None
    raw_module = _single_string_arg(project_call, source)
    if raw_module is None:
        return None
    module_path = _normalize_module_path(raw_module)
    if module_path is None:
        return None

    if _call_name(right, source) != "file":
        return None
    raw_dir = _single_string_arg(right, source)
    if raw_dir is None:
        return None
    normalized_dir = _normalize_project_dir(raw_dir)
    if normalized_dir is None:
        return None
    return _ProjectDirOverride(module=module_path, directory=normalized_dir)


def _parse_settings_modules(settings_file: Path) -> dict[str, str]:
    """Return ``{module_path: relative_posix_dir}`` from ``settings.gradle.kts``."""
    source = settings_file.read_bytes()
    root = _parse_kotlin(source)

    modules: dict[str, str] = {}
    overrides: list[_ProjectDirOverride] = []

    for child in root.children:
        if child.type == "call_expression" and _call_name(child, source) == "include":
            for arg in _value_arguments(child):
                if len(arg.children) != 1:
                    continue
                raw = _extract_plain_string(arg.children[0], source)
                if raw is None:
                    continue
                module_path = _normalize_module_path(raw)
                if module_path is None:
                    continue
                default_dir = "/".join(module_path.lstrip(":").split(":"))
                modules[module_path] = default_dir
        elif child.type == "assignment":
            override = _parse_project_dir_override(child, source)
            if override is not None:
                overrides.append(override)

    for override in overrides:
        if override.module in modules:
            modules[override.module] = override.directory

    return modules


def _load_catalog_plugins(project_root: Path) -> dict[str, str]:
    """Map normalized version-catalog plugin keys to plugin IDs."""
    catalog_file = project_root / "gradle" / "libs.versions.toml"
    if not _is_confined_file(catalog_file, project_root):
        return {}
    try:
        with catalog_file.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError:
        return {}

    plugins_section = data.get("plugins")
    if not isinstance(plugins_section, dict):
        return {}

    resolved: dict[str, str] = {}
    for key, value in plugins_section.items():
        if not isinstance(key, str):
            continue
        if isinstance(value, str):
            plugin_id = value.split(":", 1)[0].strip()
            if not plugin_id:
                continue
        elif isinstance(value, dict):
            raw_id = value.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            plugin_id = raw_id
        else:
            continue
        normalized_key = key.replace("-", ".").replace("_", ".")
        resolved[normalized_key] = plugin_id
    return resolved


def _unwrap_plugin_call(stmt: Node, source: bytes) -> Node | None:
    """Unwrap infix/chained ``version`` and ``apply`` modifiers from a plugin statement.

    Returns the inner ``call_expression`` when the plugin is applied, or ``None`` when an
    ``apply`` modifier is ``false`` or non-literal (anything other than ``true``).
    """
    current = stmt
    while True:
        if current.type == "infix_expression" and len(current.children) == 3:
            lhs, op, rhs = current.children
            if op.type != "identifier":
                return None
            op_name = _node_text(op, source)
            if op_name == "version":
                current = lhs
                continue
            if op_name == "apply":
                if _node_text(rhs, source) != "true":
                    return None
                current = lhs
                continue
            return None

        if current.type == "call_expression" and current.children:
            callee = current.children[0]
            if callee.type == "navigation_expression" and len(callee.children) >= 3:
                receiver, dot, member = callee.children[0], callee.children[1], callee.children[2]
                if dot.type == "." and member.type == "identifier":
                    member_name = _node_text(member, source)
                    if member_name == "version":
                        current = receiver
                        continue
                    if member_name == "apply":
                        args = _value_arguments(current)
                        if len(args) != 1 or len(args[0].children) != 1:
                            return None
                        if _node_text(args[0].children[0], source) != "true":
                            return None
                        current = receiver
                        continue
                return None
            return current

        return None


def _extract_navigation_chain(node: Node, source: bytes) -> str | None:
    if node.type == "identifier":
        return _node_text(node, source)
    if node.type == "navigation_expression" and len(node.children) >= 3:
        head = _extract_navigation_chain(node.children[0], source)
        member = node.children[2]
        if head is not None and node.children[1].type == "." and member.type == "identifier":
            return f"{head}.{_node_text(member, source)}"
    return None


def _extract_apply_plugin_id(call_node: Node, source: bytes) -> str | None:
    for arg in _value_arguments(call_node):
        children = arg.children
        if (
            len(children) == 3
            and children[0].type == "identifier"
            and _node_text(children[0], source) == "plugin"
            and children[1].type == "="
        ):
            return _extract_plain_string(children[2], source)
    return None


def _detect_module_kind(build_file: Path, project_root: Path) -> ModuleKind:
    source = build_file.read_bytes()
    root = _parse_kotlin(source)
    catalog_plugins = _load_catalog_plugins(project_root)

    plugin_ids: set[str] = set()
    has_android_block = False

    for child in root.children:
        if child.type != "call_expression":
            continue
        name = _call_name(child, source)
        if name == "android" and _annotated_lambda_body(child) is not None:
            has_android_block = True
        elif name == "apply":
            applied = _extract_apply_plugin_id(child, source)
            if applied is not None:
                plugin_ids.add(applied)
        elif name == "plugins":
            body = _annotated_lambda_body(child)
            if body is None:
                continue
            for stmt in body:
                plugin_call = _unwrap_plugin_call(stmt, source)
                if plugin_call is None:
                    continue
                stmt_name = _call_name(plugin_call, source)
                if stmt_name == "id":
                    plugin_id = _single_string_arg(plugin_call, source)
                    if plugin_id is not None:
                        plugin_ids.add(plugin_id)
                elif stmt_name == "kotlin":
                    kotlin_plugin = _single_string_arg(plugin_call, source)
                    if kotlin_plugin is not None:
                        plugin_ids.add(f"org.jetbrains.kotlin.{kotlin_plugin}")
                elif stmt_name == "alias":
                    args = _value_arguments(plugin_call)
                    if len(args) != 1 or len(args[0].children) != 1:
                        continue
                    chain = _extract_navigation_chain(args[0].children[0], source)
                    if chain is not None and chain.startswith("libs.plugins."):
                        raw_key = chain.removeprefix("libs.plugins.")
                        normalized_key = raw_key.replace("-", ".").replace("_", ".")
                        if normalized_key in catalog_plugins:
                            plugin_ids.add(catalog_plugins[normalized_key])

    if has_android_block or (plugin_ids & _ANDROID_PLUGIN_IDS):
        return ModuleKind.ANDROID
    return ModuleKind.JVM


def _resolve_test_source_root(mod_path: Path, mod_dir: str, project_root: Path) -> str:
    prefix = f"{mod_dir}/" if mod_dir else ""
    if _is_confined_dir(mod_path / "src" / "test" / "kotlin", project_root):
        suffix = "src/test/kotlin"
    elif _is_confined_dir(mod_path / "src" / "test" / "java", project_root):
        suffix = "src/test/java"
    else:
        suffix = "src/test/kotlin"
    return f"{prefix}{suffix}"


def _ingest_target_sync(project_dir: Path, target_file: str) -> TargetLocation | AgentError:
    project_root = project_dir.resolve()
    if not project_root.is_dir():
        return _error(
            AgentErrorCode.NO_GRADLE_WRAPPER,
            f"Project directory does not exist: {project_dir}",
        )
    if not _is_confined_file(project_root / WRAPPER_NAME, project_root):
        return _error(
            AgentErrorCode.NO_GRADLE_WRAPPER,
            f"Gradle wrapper {WRAPPER_NAME!r} not found in {project_root}",
        )

    if len(target_file) > PATH_MAX_CHARS:
        return _error(
            AgentErrorCode.TARGET_NOT_FOUND,
            f"Target path exceeds {PATH_MAX_CHARS} characters: {target_file!r}",
        )
    if PureWindowsPath(target_file).drive:
        return _error(
            AgentErrorCode.TARGET_NOT_FOUND,
            f"Target path must not include a drive prefix: {target_file!r}",
        )
    try:
        validate_relative_path(target_file)
    except ValueError as exc:
        return _error(AgentErrorCode.TARGET_NOT_FOUND, f"Invalid target path: {exc}")

    candidate = (project_root / target_file).resolve()
    if not candidate.is_relative_to(project_root) or not candidate.is_file():
        return _error(
            AgentErrorCode.TARGET_NOT_FOUND,
            f"Target file not found within project root: {target_file!r}",
        )

    try:
        validate_source_path(target_file, "main")
    except ValueError as exc:
        return _error(AgentErrorCode.NOT_MAIN_SOURCE, f"Target is not a main Kotlin source: {exc}")

    mod_dir = module_dir(target_file, "main")
    mod_path = project_root / mod_dir if mod_dir else project_root
    build_file = mod_path / "build.gradle.kts"
    if not _is_confined_file(build_file, project_root):
        return _error(
            AgentErrorCode.MODULE_NOT_FOUND,
            f"Missing build.gradle.kts in {describe_dir(mod_dir)}",
        )

    if mod_dir == "":
        module = ":"
    else:
        settings_file = project_root / "settings.gradle.kts"
        if not _is_confined_file(settings_file, project_root):
            return _error(
                AgentErrorCode.MODULE_NOT_FOUND,
                "Missing settings.gradle.kts at project root for submodule target",
            )
        modules = _parse_settings_modules(settings_file)
        matches = [name for name, directory in modules.items() if directory == mod_dir]
        if len(matches) != 1:
            return _error(
                AgentErrorCode.MODULE_NOT_FOUND,
                f"Expected exactly one included Gradle module for {describe_dir(mod_dir)}, "
                f"found {len(matches)}",
            )
        module = matches[0]

    module_kind = _detect_module_kind(build_file, project_root)
    test_source_root = _resolve_test_source_root(mod_path, mod_dir, project_root)

    return TargetLocation(
        module=module,
        module_kind=module_kind,
        source_file=target_file,
        test_source_root=test_source_root,
    )


async def ingest_target(project_dir: Path, target_file: str) -> TargetLocation | AgentError:
    """Resolve ``target_file`` within ``project_dir`` to a ``TargetLocation`` or ``AgentError``."""
    return await asyncio.to_thread(_ingest_target_sync, project_dir, target_file)
