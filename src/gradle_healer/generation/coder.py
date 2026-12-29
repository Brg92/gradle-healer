"""Coder generation logic: invokes a BaseChatModel, checks D14/D23, and writes the test file."""

import asyncio
import contextlib
import logging
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from langchain_core.language_models.chat_models import BaseChatModel
from tree_sitter import Node

from gradle_healer.analysis._kts import node_text, parse_kotlin
from gradle_healer.core.schemas import (
    PATH_MAX_CHARS,
    CodePatchPlan,
    TargetClassContext,
    validate_source_path,
)
from gradle_healer.core.state import (
    AgentError,
    AgentErrorCode,
    AgentStage,
    GeneratedTest,
    TargetLocation,
    TouchedFile,
)
from gradle_healer.generation._llm import (
    MESSAGE_MAX_CHARS,
    MODEL_OUTPUT_MAX_CHARS,
    is_truncated,
    log_token_usage,
    message_char_count,
    truncate,
)
from gradle_healer.prompts._repair import RepairContext
from gradle_healer.prompts.coder import (
    PROMPT_VERSION,
    REPAIR_PROMPT_VERSION,
    build_coder_messages,
)

logger = logging.getLogger(__name__)

_GENERATED_CONTENT_MAX_CHARS = 100_000
_OPEN_FENCE_RE = re.compile(r"^\s*(`{3,})(.*)$")
_CLOSE_FENCE_RE = re.compile(r"^\s*(`{3,})\s*$")
_KOTLIN_FENCE_TAGS = frozenset({"kotlin", "kt"})
_DISALLOWED_TEST_CLASS_MODIFIERS = frozenset(
    {"private", "protected", "abstract", "sealed", "enum", "annotation"}
)
_NON_PUBLIC_METHOD_MODIFIERS = frozenset({"private", "protected"})


@dataclass(frozen=True, slots=True)
class _FenceExtraction:
    blocks: list[str]
    has_trailing_unclosed_kotlin: bool


def _coder_error(
    code: AgentErrorCode,
    message: str,
    *,
    model_output: str | None = None,
) -> AgentError:
    return AgentError(
        stage=AgentStage.CODER,
        code=code,
        message=truncate(message, MESSAGE_MAX_CHARS),
        model_output=(
            truncate(model_output, MODEL_OUTPUT_MAX_CHARS) if model_output is not None else None
        ),
    )


def _preflight_path_check(
    project_dir: Path,
    target: TargetLocation,
    plan: CodePatchPlan,
    *,
    allow_overwrite: bool,
) -> AgentError | None:
    test_file = plan.test_file
    if len(test_file) > PATH_MAX_CHARS:
        return _coder_error(
            AgentErrorCode.UNSAFE_PATH,
            f"Test file path exceeds {PATH_MAX_CHARS} characters: {test_file!r}",
        )
    if PureWindowsPath(test_file).drive:
        return _coder_error(
            AgentErrorCode.UNSAFE_PATH,
            f"Test file path must not include a drive prefix: {test_file!r}",
        )
    try:
        validate_source_path(test_file, "test")
    except ValueError as exc:
        return _coder_error(AgentErrorCode.UNSAFE_PATH, f"Invalid test file path: {exc}")

    expected_prefix = f"{target.test_source_root}/"
    if not test_file.startswith(expected_prefix):
        return _coder_error(
            AgentErrorCode.UNSAFE_PATH,
            f"Test file {test_file!r} is outside expected test source root "
            f"{target.test_source_root!r}",
        )

    project_root = project_dir.resolve()
    if not project_root.is_dir():
        return _coder_error(
            AgentErrorCode.UNSAFE_PATH,
            f"Project directory does not exist: {project_dir}",
        )

    dest_path = project_root / test_file
    rel_parent = Path(test_file).parent
    current = project_root
    for part in rel_parent.parts:
        current = current / part
        if (current.exists() or current.is_symlink()) and (
            not current.resolve().is_relative_to(project_root) or not current.is_dir()
        ):
            return _coder_error(
                AgentErrorCode.UNSAFE_PATH,
                f"Test file ancestor escapes project root or is not a directory: "
                f"{current.relative_to(project_root).as_posix()!r}",
            )

    if allow_overwrite:
        if dest_path.is_symlink() or (dest_path.exists() and not dest_path.is_file()):
            return _coder_error(
                AgentErrorCode.UNSAFE_PATH,
                f"Test file destination is a symlink or not a regular file: {test_file!r}",
            )
    elif dest_path.exists() or dest_path.is_symlink():
        return _coder_error(
            AgentErrorCode.TEST_FILE_EXISTS,
            f"Test file already exists and will not be overwritten: {test_file!r}",
        )
    return None


def _extract_kotlin_blocks(raw_text: str) -> _FenceExtraction:
    """Return closed ``kotlin``/``kt`` fenced blocks and flag any trailing unclosed one."""
    blocks: list[str] = []
    open_len: int | None = None
    open_lang = ""
    buffer: list[str] = []

    for line in raw_text.split("\n"):
        if open_len is None:
            match = _OPEN_FENCE_RE.match(line)
            if match is not None:
                open_len = len(match.group(1))
                info = match.group(2).strip()
                open_lang = info.split()[0].lower() if info else ""
                buffer = []
            continue

        close_match = _CLOSE_FENCE_RE.match(line)
        if close_match is not None and len(close_match.group(1)) >= open_len:
            if open_lang in _KOTLIN_FENCE_TAGS:
                blocks.append("\n".join(buffer))
            open_len = None
            open_lang = ""
            buffer = []
            continue

        buffer.append(line)

    has_trailing_unclosed = open_len is not None and open_lang in _KOTLIN_FENCE_TAGS
    return _FenceExtraction(blocks=blocks, has_trailing_unclosed_kotlin=has_trailing_unclosed)


def _normalize_code(block: str) -> str:
    lines = block.split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def _modifiers(node: Node, source: bytes) -> set[str]:
    result: set[str] = set()
    for child in node.children:
        if child.type == "modifiers":
            for mod in child.children:
                if mod.type == "annotation":
                    continue
                result.add(node_text(mod, source).strip())
    return result


def _extract_package(root: Node, source: bytes) -> str | None:
    for child in root.children:
        if child.type == "package_header":
            for inner in child.children:
                if inner.type == "qualified_identifier":
                    return node_text(inner, source).strip()
    return None


def _find_test_class(root: Node, source: bytes, class_name: str) -> Node | None:
    for child in root.children:
        if child.type != "class_declaration":
            continue
        if _modifiers(child, source) & _DISALLOWED_TEST_CLASS_MODIFIERS:
            continue
        if not any(part.type == "class" for part in child.children):
            continue
        name_node = child.child_by_field_name("name")
        if name_node is not None and node_text(name_node, source).strip() == class_name:
            return child
    return None


def _has_test_annotation(func_node: Node, source: bytes) -> bool:
    for child in func_node.children:
        if child.type != "modifiers":
            continue
        for mod in child.children:
            if mod.type != "annotation":
                continue
            type_nodes: list[Node] = []
            for part in mod.children:
                if part.type == "user_type":
                    type_nodes.append(part)
                elif part.type == "constructor_invocation":
                    type_nodes.extend(c for c in part.children if c.type == "user_type")
            for type_node in type_nodes:
                base = node_text(type_node, source).split("<", 1)[0]
                if base.rsplit(".", 1)[-1].strip() == "Test":
                    return True
    return False


def _collect_method_names(class_node: Node, source: bytes) -> set[str]:
    body = next((c for c in class_node.children if c.type == "class_body"), None)
    if body is None:
        return set()
    names: set[str] = set()
    for child in body.children:
        if child.type != "function_declaration":
            continue
        if _modifiers(child, source) & _NON_PUBLIC_METHOD_MODIFIERS:
            continue
        if not _has_test_annotation(child, source):
            continue
        name_node = child.child_by_field_name("name")
        if name_node is not None:
            names.add(node_text(name_node, source).strip())
    return names


def _check_d23_structure(
    code: str,
    context: TargetClassContext,
    plan: CodePatchPlan,
    model_output: str,
) -> AgentError | None:
    """Check package, test class declaration, and planned backticked method names (D23).

    Intentionally does NOT reject ``root.has_error``: Kotlin syntax and type errors are
    verified deterministically by Gradle/kotlinc in the Verifier stage (D20).
    """
    source = code.encode("utf-8")
    root = parse_kotlin(source)

    found_package = _extract_package(root, source)
    if found_package != context.package:
        return _coder_error(
            AgentErrorCode.CODE_MISMATCH,
            f"Generated package {found_package!r} does not match expected {context.package!r}",
            model_output=model_output,
        )

    class_node = _find_test_class(root, source, plan.test_class_name)
    if class_node is None:
        return _coder_error(
            AgentErrorCode.CODE_MISMATCH,
            f"Generated file does not declare top-level non-private class {plan.test_class_name!r}",
            model_output=model_output,
        )

    method_names = _collect_method_names(class_node, source)
    missing = [case.name for case in plan.test_cases if f"`{case.name}`" not in method_names]
    if missing:
        rendered = ", ".join(repr(name) for name in missing)
        return _coder_error(
            AgentErrorCode.CODE_MISMATCH,
            f"Generated class is missing @Test-annotated, backtick-quoted planned test "
            f"method(s): {rendered}",
            model_output=model_output,
        )

    return None


def _write_test_file_atomic(
    project_dir: Path,
    plan: CodePatchPlan,
    code: str,
    model_output: str,
    *,
    allow_overwrite: bool,
) -> GeneratedTest | AgentError:
    project_root = project_dir.resolve()
    dest_path = project_root / plan.test_file
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if not dest_path.parent.resolve().is_relative_to(project_root):
        return _coder_error(
            AgentErrorCode.UNSAFE_PATH,
            f"Resolved destination directory escapes project root: {plan.test_file!r}",
            model_output=model_output,
        )
    if not allow_overwrite:
        try:
            with dest_path.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(code)
        except FileExistsError:
            return _coder_error(
                AgentErrorCode.TEST_FILE_EXISTS,
                f"Test file already exists and will not be overwritten: {plan.test_file!r}",
                model_output=model_output,
            )
        return GeneratedTest(path=plan.test_file, content=code)

    if dest_path.is_symlink() or (dest_path.exists() and not dest_path.is_file()):
        return _coder_error(
            AgentErrorCode.UNSAFE_PATH,
            f"Test file destination is a symlink or not a regular file: {plan.test_file!r}",
            model_output=model_output,
        )

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=dest_path.parent,
            prefix=f".{dest_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(code)
        tmp_path.replace(dest_path)
    except OSError as exc:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        return _coder_error(
            AgentErrorCode.UNSAFE_PATH,
            f"Failed to atomically overwrite test file {plan.test_file!r}: {exc}",
            model_output=model_output,
        )
    return GeneratedTest(path=plan.test_file, content=code)


async def generate_test_file(
    project_dir: Path,
    model: BaseChatModel,
    target: TargetLocation,
    context: TargetClassContext,
    plan: CodePatchPlan,
    *,
    repair: RepairContext | None = None,
    touched_files: Sequence[TouchedFile] = (),
) -> GeneratedTest | AgentError:
    """Generate, structurally verify, and atomically write a Kotlin unit test file."""
    allow_overwrite = any(item.path == plan.test_file for item in touched_files)
    preflight_error = await asyncio.to_thread(
        _preflight_path_check,
        project_dir,
        target,
        plan,
        allow_overwrite=allow_overwrite,
    )
    if preflight_error is not None:
        return preflight_error

    prompt_version = REPAIR_PROMPT_VERSION if repair is not None else PROMPT_VERSION
    messages = build_coder_messages(target, context, plan, repair=repair)
    logger.info(
        "Invoking coder (prompt=%s, chars=%d, target=%s, test_file=%s)",
        prompt_version,
        message_char_count(messages),
        context.fully_qualified_name,
        plan.test_file,
    )

    raw = await model.ainvoke(messages)
    log_token_usage(logger, "Coder", prompt_version, raw)

    raw_text = raw.text.replace("\r\n", "\n").replace("\r", "\n")
    model_output = truncate(raw_text, MODEL_OUTPUT_MAX_CHARS)

    if is_truncated(raw):
        return _coder_error(
            AgentErrorCode.OUTPUT_TRUNCATED,
            "Coder output was truncated before completing the Kotlin test file",
            model_output=model_output,
        )

    extraction = _extract_kotlin_blocks(raw_text)
    if not extraction.blocks:
        return _coder_error(
            AgentErrorCode.NO_CODE_BLOCK,
            "Coder response did not contain a closed ```kotlin or ```kt code block",
            model_output=model_output,
        )
    if len(extraction.blocks) > 1 or extraction.has_trailing_unclosed_kotlin:
        count = len(extraction.blocks) + (1 if extraction.has_trailing_unclosed_kotlin else 0)
        return _coder_error(
            AgentErrorCode.AMBIGUOUS_CODE_BLOCK,
            f"Coder response contained {count} Kotlin code blocks; expected exactly 1",
            model_output=model_output,
        )

    code = _normalize_code(extraction.blocks[0])
    if not code or len(code) > _GENERATED_CONTENT_MAX_CHARS:
        return _coder_error(
            AgentErrorCode.CODE_MISMATCH,
            f"Extracted Kotlin code length ({len(code)}) is empty or exceeds "
            f"{_GENERATED_CONTENT_MAX_CHARS} characters",
            model_output=model_output,
        )

    mismatch = _check_d23_structure(code, context, plan, model_output)
    if mismatch is not None:
        return mismatch

    return await asyncio.to_thread(
        _write_test_file_atomic,
        project_dir,
        plan,
        code,
        model_output,
        allow_overwrite=allow_overwrite,
    )
