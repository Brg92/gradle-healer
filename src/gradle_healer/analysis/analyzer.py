"""Deterministic Analyzer stage: extracts a TargetClassContext via tree-sitter-kotlin.

All blocking filesystem, TOML, and tree-sitter-kotlin work runs off the event loop via
``asyncio.to_thread``. No Gradle process or LLM is invoked.
"""

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from gradle_healer.analysis._kts import (
    annotated_lambda_body,
    call_name,
    extract_navigation_chain,
    extract_plain_string,
    is_confined_dir,
    is_confined_file,
    load_version_catalog,
    named_string_arg,
    node_text,
    non_comment_children,
    normalize_catalog_key,
    parse_kotlin,
    single_string_arg,
    value_arguments,
)
from gradle_healer.core.schemas import (
    JVM_PACKAGE_PATTERN,
    KOTLIN_IDENTIFIER_PATTERN,
    PATH_MAX_CHARS,
    ClassKind,
    FunctionSignature,
    Parameter,
    PropertySignature,
    RelatedType,
    SourceLocation,
    TargetClassContext,
    TestLibrary,
)
from gradle_healer.core.state import AgentError, AgentErrorCode, AgentStage, TargetLocation
from gradle_healer.core.validation import module_dir

_MESSAGE_MAX_CHARS = 500
_SOURCE_CODE_MAX_CHARS = 20_000
_NAME_MAX_CHARS = 150
_TYPE_MAX_CHARS = 200
_DECLARATION_MAX_CHARS = 2_000
_MAX_SYNTAX_LOCATIONS = 10
_MAX_CONSTRUCTOR_PARAMS = 20
_MAX_FUNCTIONS = 50
_MAX_STATE_PROPERTIES = 20
_MAX_RELATED_TYPES = 20
_ELLIPSIS = "…"

_IDENTIFIER_RE = re.compile(KOTLIN_IDENTIFIER_PATTERN)
_JVM_PACKAGE_RE = re.compile(JVM_PACKAGE_PATTERN)
_TYPE_REF_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
_LEADING_ANNOTATION_RE = re.compile(r"^@[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?:\([^()]*\))?\s*")

_FLOW_TYPE_NAMES = frozenset(
    {
        "Flow",
        "StateFlow",
        "SharedFlow",
        "MutableStateFlow",
        "MutableSharedFlow",
    }
)
_UNIT_TEST_CONFIGS = frozenset(
    {"testImplementation", "testDebugImplementation", "testApi", "testCompileOnly"}
)
_PLATFORM_HELPERS = frozenset({"platform", "enforcedPlatform"})
_IGNORED_SCAN_DIRS = frozenset({"build", ".gradle", ".git"})
_SKIPPED_TYPE_NAMES = frozenset(
    {
        "Any",
        "Boolean",
        "Byte",
        "Char",
        "Double",
        "Float",
        "Int",
        "List",
        "Long",
        "Map",
        "MutableList",
        "MutableMap",
        "MutableSet",
        "Nothing",
        "Set",
        "Short",
        "String",
        "Unit",
        "in",
        "out",
        "suspend",
    }
)


@dataclass(frozen=True, slots=True)
class _FileImports:
    explicit: dict[str, str]
    wildcards: list[str]


@dataclass(frozen=True, slots=True)
class _DeclarationCandidate:
    name: str
    kind: ClassKind
    node: Node


@dataclass(frozen=True, slots=True)
class _IndexedType:
    fqn: str
    package: str
    simple_name: str
    source_file: str
    source_bytes: bytes
    root: Node
    node: Node
    imports: _FileImports


@dataclass(frozen=True, slots=True)
class _ConstructorExtraction:
    params: list[Parameter]
    properties: list[PropertySignature]


@dataclass(frozen=True, slots=True)
class _ReturnTypeInfo:
    return_type: str | None
    returns_flow: bool | None


@dataclass(frozen=True, slots=True)
class _ExtractedMembers:
    constructor_params: list[Parameter]
    functions: list[FunctionSignature]
    state_properties: list[PropertySignature]


def _error(
    code: AgentErrorCode,
    message: str,
    locations: list[SourceLocation] | None = None,
) -> AgentError:
    if len(message) > _MESSAGE_MAX_CHARS:
        message = message[: _MESSAGE_MAX_CHARS - len(_ELLIPSIS)] + _ELLIPSIS
    return AgentError(
        stage=AgentStage.ANALYZER,
        code=code,
        message=message,
        locations=locations or [],
    )


def _clean_type(text: str) -> str:
    return " ".join(text.split())


def _is_valid_identifier(name: str) -> bool:
    return len(name) <= _NAME_MAX_CHARS and bool(_IDENTIFIER_RE.fullmatch(name))


def _is_flow_type(type_text: str) -> bool:
    cleaned = type_text.strip()
    while True:
        match = _LEADING_ANNOTATION_RE.match(cleaned)
        if match is None:
            break
        cleaned = cleaned[match.end() :].lstrip()
    if not cleaned or cleaned.endswith("?") or cleaned.startswith("("):
        return False
    base = cleaned.split("<", 1)[0].strip()
    if "->" in base:
        return False
    simple = base.split(".")[-1]
    return simple in _FLOW_TYPE_NAMES


def _modifiers(node: Node, source: bytes) -> set[str]:
    result: set[str] = set()
    for child in node.children:
        if child.type == "modifiers":
            for mod in child.children:
                if mod.type == "annotation":
                    continue
                result.add(node_text(mod, source).strip())
    return result


def _is_non_public_member(mods: set[str]) -> bool:
    return "private" in mods or "protected" in mods


def _extract_package(root: Node, source: bytes) -> str | None:
    for child in root.children:
        if child.type == "package_header":
            for inner in child.children:
                if inner.type == "qualified_identifier":
                    pkg = node_text(inner, source).strip()
                    if len(pkg) <= PATH_MAX_CHARS and _JVM_PACKAGE_RE.fullmatch(pkg):
                        return pkg
    return None


def _extract_imports(root: Node, source: bytes) -> _FileImports:
    explicit: dict[str, str] = {}
    wildcards: list[str] = []
    for child in root.children:
        if child.type != "import":
            continue
        qi_node: Node | None = None
        is_wildcard = False
        alias_name: str | None = None
        seen_as = False
        for inner in child.children:
            if inner.type == "qualified_identifier":
                qi_node = inner
            elif inner.type == "*":
                is_wildcard = True
            elif inner.type == "as":
                seen_as = True
            elif seen_as and inner.type == "identifier":
                alias_name = node_text(inner, source).strip()
                seen_as = False
        if qi_node is None:
            continue
        fqn = node_text(qi_node, source).strip()
        if is_wildcard:
            wildcards.append(fqn)
        else:
            simple = alias_name if alias_name else fqn.rsplit(".", 1)[-1]
            explicit[simple] = fqn
    return _FileImports(explicit=explicit, wildcards=wildcards)


def _declaration_name(node: Node, source: bytes) -> str | None:
    name_node = node.child_by_field_name("name")
    if name_node is None or name_node.type != "identifier":
        return None
    name = node_text(name_node, source).strip()
    return name if _is_valid_identifier(name) else None


def _classify_declaration(node: Node, source: bytes) -> _DeclarationCandidate | None:
    mods = _modifiers(node, source)
    if _is_non_public_member(mods):
        return None
    name = _declaration_name(node, source)
    if name is None:
        return None

    if node.type == "object_declaration":
        return _DeclarationCandidate(name=name, kind=ClassKind.OBJECT, node=node)
    if node.type != "class_declaration":
        return None
    if not any(child.type == "class" for child in node.children):
        return None
    if "enum" in mods or "annotation" in mods:
        return None
    if "data" in mods:
        kind = ClassKind.DATA_CLASS
    elif "abstract" in mods or "sealed" in mods:
        kind = ClassKind.ABSTRACT_CLASS
    else:
        kind = ClassKind.CLASS
    return _DeclarationCandidate(name=name, kind=kind, node=node)


def _select_target_declaration(
    root: Node, source: bytes, stem: str
) -> _DeclarationCandidate | None:
    candidates: list[_DeclarationCandidate] = []
    for child in root.children:
        candidate = _classify_declaration(child, source)
        if candidate is not None:
            candidates.append(candidate)

    for candidate in candidates:
        if candidate.name == stem:
            return candidate
    if len(candidates) == 1:
        return candidates[0]
    return None


def _collect_syntax_locations(
    root: Node, raw_bytes: bytes, source_file: str
) -> list[SourceLocation]:
    lines_bytes = raw_bytes.split(b"\n")
    locations: list[SourceLocation] = []
    stack: list[Node] = [root]
    while stack and len(locations) < _MAX_SYNTAX_LOCATIONS:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            row = node.start_point.row
            byte_col = node.start_point.column
            line_bytes = lines_bytes[row] if row < len(lines_bytes) else b""
            char_col = len(line_bytes[:byte_col].decode("utf-8", errors="replace")) + 1
            locations.append(SourceLocation(file=source_file, line=row + 1, column=char_col))
            continue
        for child in reversed(node.children):
            stack.append(child)
    return locations


def _build_source_excerpt(root: Node, source: bytes, target_node: Node) -> str:
    parts: list[str] = []
    imports: list[str] = []
    for child in root.children:
        if child.type == "package_header":
            parts.append(node_text(child, source).strip())
        elif child.type == "import":
            imports.append(node_text(child, source).strip())
    if imports:
        if parts:
            parts.append("")
        parts.extend(imports)
    if parts:
        parts.append("")
    parts.append(node_text(target_node, source).strip())
    return "\n".join(parts)


def _node_type_after_colon(node: Node, source: bytes) -> str | None:
    seen_colon = False
    for child in non_comment_children(node):
        if child.type == ":":
            seen_colon = True
            continue
        if seen_colon:
            if child.type in ("=", "function_body", "getter", "setter", "delegate"):
                break
            cleaned = _clean_type(node_text(child, source))
            return cleaned if cleaned and len(cleaned) <= _TYPE_MAX_CHARS else None
    return None


def _class_body_node(decl_node: Node) -> Node | None:
    for child in decl_node.children:
        if child.type == "class_body":
            return child
    return None


def _extract_constructor_and_ctor_properties(
    decl_node: Node, source: bytes, kind: ClassKind
) -> _ConstructorExtraction:
    if kind is ClassKind.OBJECT:
        return _ConstructorExtraction(params=[], properties=[])
    ctor_node: Node | None = None
    for child in decl_node.children:
        if child.type == "primary_constructor":
            ctor_node = child
            break
    if ctor_node is None:
        return _ConstructorExtraction(params=[], properties=[])
    if _is_non_public_member(_modifiers(ctor_node, source)):
        return _ConstructorExtraction(params=[], properties=[])

    params_container: Node | None = None
    for child in ctor_node.children:
        if child.type == "class_parameters":
            params_container = child
            break
    if params_container is None:
        return _ConstructorExtraction(params=[], properties=[])

    params: list[Parameter] = []
    seen_param_names: set[str] = set()
    props: list[PropertySignature] = []
    seen_prop_names: set[str] = set()

    for child in params_container.children:
        if child.type != "class_parameter":
            continue
        ident = next((c for c in child.children if c.type == "identifier"), None)
        if ident is None:
            continue
        name = node_text(ident, source).strip()
        if not _is_valid_identifier(name):
            continue
        type_text = _node_type_after_colon(child, source)
        if type_text is None:
            continue
        if name not in seen_param_names and len(params) < _MAX_CONSTRUCTOR_PARAMS:
            params.append(Parameter(name=name, type=type_text))
            seen_param_names.add(name)

        is_property = any(c.type in ("val", "var") for c in child.children)
        if (
            is_property
            and not _is_non_public_member(_modifiers(child, source))
            and name not in seen_prop_names
            and len(props) < _MAX_STATE_PROPERTIES
        ):
            props.append(
                PropertySignature(
                    name=name,
                    type=type_text,
                    is_flow=_is_flow_type(type_text),
                )
            )
            seen_prop_names.add(name)

    return _ConstructorExtraction(params=params, properties=props)


def _extract_property_signature(prop_node: Node, source: bytes) -> PropertySignature | None:
    if _is_non_public_member(_modifiers(prop_node, source)):
        return None
    var_decl = next((c for c in prop_node.children if c.type == "variable_declaration"), None)
    if var_decl is None:
        return None
    ident = next((c for c in var_decl.children if c.type == "identifier"), None)
    if ident is None:
        return None
    name = node_text(ident, source).strip()
    if not _is_valid_identifier(name):
        return None
    type_text = _node_type_after_colon(var_decl, source)
    if type_text is None:
        return PropertySignature(name=name, type=None, is_flow=None)
    return PropertySignature(name=name, type=type_text, is_flow=_is_flow_type(type_text))


def _is_extension_function(func_node: Node) -> bool:
    seen_fun = False
    for child in func_node.children:
        if child.type == "fun":
            seen_fun = True
            continue
        if child.type == "function_value_parameters":
            return False
        if seen_fun and child.type == ".":
            return True
    return False


def _extract_return_type(func_node: Node, source: bytes) -> _ReturnTypeInfo:
    seen_params = False
    seen_colon = False
    body_node: Node | None = None
    return_type: str | None = None

    for child in non_comment_children(func_node):
        if child.type == "function_value_parameters":
            seen_params = True
            continue
        if not seen_params:
            continue
        if child.type == ":" and not seen_colon and body_node is None:
            seen_colon = True
            continue
        if seen_colon and return_type is None and child.type != "function_body":
            cleaned = _clean_type(node_text(child, source))
            if cleaned and len(cleaned) <= _TYPE_MAX_CHARS:
                return_type = cleaned
            continue
        if child.type == "function_body":
            body_node = child
            break

    if return_type is not None:
        return _ReturnTypeInfo(return_type=return_type, returns_flow=_is_flow_type(return_type))
    if body_node is None or any(c.type == "block" for c in body_node.children):
        return _ReturnTypeInfo(return_type="Unit", returns_flow=False)
    return _ReturnTypeInfo(return_type=None, returns_flow=None)


def _extract_function_signature(func_node: Node, source: bytes) -> FunctionSignature | None:
    mods = _modifiers(func_node, source)
    if _is_non_public_member(mods):
        return None
    if _is_extension_function(func_node):
        return None
    name = _declaration_name(func_node, source)
    if name is None:
        return None

    params_node = next(
        (c for c in func_node.children if c.type == "function_value_parameters"), None
    )
    if params_node is None:
        return None

    parameters: list[Parameter] = []
    seen_names: set[str] = set()
    for child in params_node.children:
        if child.type != "parameter":
            continue
        ident = next((c for c in child.children if c.type == "identifier"), None)
        if ident is None:
            return None
        param_name = node_text(ident, source).strip()
        if not _is_valid_identifier(param_name) or param_name in seen_names:
            return None
        param_type = _node_type_after_colon(child, source)
        if param_type is None:
            return None
        if len(parameters) >= _MAX_CONSTRUCTOR_PARAMS:
            return None
        parameters.append(Parameter(name=param_name, type=param_type))
        seen_names.add(param_name)

    ret_info = _extract_return_type(func_node, source)
    return FunctionSignature(
        name=name,
        parameters=parameters,
        return_type=ret_info.return_type,
        is_suspend="suspend" in mods,
        returns_flow=ret_info.returns_flow,
    )


def _extract_members(decl_node: Node, source: bytes, kind: ClassKind) -> _ExtractedMembers:
    ctor = _extract_constructor_and_ctor_properties(decl_node, source, kind)
    constructor_params = ctor.params
    state_properties = ctor.properties
    seen_prop_names = {prop.name for prop in state_properties}
    functions: list[FunctionSignature] = []
    seen_signatures: set[tuple[str, tuple[str, ...]]] = set()

    body = _class_body_node(decl_node)
    if body is not None:
        for child in body.children:
            if child.type == "companion_object":
                continue
            if child.type == "property_declaration":
                prop = _extract_property_signature(child, source)
                if (
                    prop is not None
                    and prop.name not in seen_prop_names
                    and len(state_properties) < _MAX_STATE_PROPERTIES
                ):
                    state_properties.append(prop)
                    seen_prop_names.add(prop.name)
            elif child.type == "function_declaration":
                func = _extract_function_signature(child, source)
                if func is None:
                    continue
                sig_key = (func.name, tuple(p.type for p in func.parameters))
                if sig_key not in seen_signatures and len(functions) < _MAX_FUNCTIONS:
                    functions.append(func)
                    seen_signatures.add(sig_key)

    return _ExtractedMembers(
        constructor_params=constructor_params,
        functions=functions,
        state_properties=state_properties,
    )


def _index_project_types(project_root: Path, target_mod_dir: str) -> dict[str, _IndexedType]:
    """Index top-level Kotlin type declarations under ``src/main/`` inside ``project_root``."""
    target_mod_path = project_root / target_mod_dir if target_mod_dir else project_root
    target_main = target_mod_path / "src" / "main"
    kt_files: list[Path] = []
    seen_paths: set[Path] = set()

    def _collect_from(root_dir: Path) -> None:
        if not is_confined_dir(root_dir, project_root):
            return
        for path in sorted(root_dir.rglob("*.kt")):
            if any(part in _IGNORED_SCAN_DIRS for part in path.parts):
                continue
            if "src" not in path.parts:
                continue
            try:
                rel = path.resolve().relative_to(project_root)
            except ValueError:
                continue
            parts = rel.parts
            if not any(parts[i : i + 2] == ("src", "main") for i in range(len(parts) - 2)):
                continue
            resolved = path.resolve()
            if resolved in seen_paths or not resolved.is_file():
                continue
            seen_paths.add(resolved)
            kt_files.append(resolved)

    _collect_from(target_main)
    _collect_from(project_root)

    indexed: dict[str, _IndexedType] = {}
    for file_path in kt_files:
        rel_posix = file_path.relative_to(project_root).as_posix()
        raw = file_path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        root = parse_kotlin(raw)
        package = _extract_package(root, raw)
        if package is None:
            continue
        imports = _extract_imports(root, raw)
        for child in root.children:
            if child.type not in ("class_declaration", "object_declaration"):
                continue
            if _is_non_public_member(_modifiers(child, raw)):
                continue
            name = _declaration_name(child, raw)
            if name is None:
                continue
            fqn = f"{package}.{name}"
            if (
                fqn not in indexed
                and len(fqn) <= PATH_MAX_CHARS
                and len(rel_posix) <= PATH_MAX_CHARS
            ):
                indexed[fqn] = _IndexedType(
                    fqn=fqn,
                    package=package,
                    simple_name=name,
                    source_file=rel_posix,
                    source_bytes=raw,
                    root=root,
                    node=child,
                    imports=imports,
                )
    return indexed


def _extract_type_refs(type_texts: list[str]) -> list[str]:
    refs: list[str] = []
    seen: set[str] = set()
    for text in type_texts:
        for match in _TYPE_REF_RE.findall(text):
            if match in _SKIPPED_TYPE_NAMES or match in seen:
                continue
            seen.add(match)
            refs.append(match)
    return refs


def _resolve_type_fqn(
    ref: str,
    package: str,
    imports: _FileImports,
    indexed: dict[str, _IndexedType],
) -> str | None:
    if ref in indexed:
        return ref
    if ref in imports.explicit:
        candidate = imports.explicit[ref]
        if candidate in indexed:
            return candidate
    same_pkg = f"{package}.{ref}"
    if same_pkg in indexed:
        return same_pkg
    for wildcard in imports.wildcards:
        candidate = f"{wildcard}.{ref}"
        if candidate in indexed:
            return candidate
    return None


def _declaration_header(node: Node, source: bytes) -> str:
    body = next((c for c in node.children if c.type in ("class_body", "enum_class_body")), None)
    end_byte = body.start_byte if body is not None else node.end_byte
    return source[node.start_byte : end_byte].decode("utf-8", errors="replace").strip()


def _format_property_header(prop_node: Node, source: bytes) -> str | None:
    if _is_non_public_member(_modifiers(prop_node, source)):
        return None
    cutoff = prop_node.end_byte
    for child in prop_node.children:
        if child.type in ("=", "getter", "setter", "delegate"):
            cutoff = child.start_byte
            break
    text = source[prop_node.start_byte : cutoff].decode("utf-8", errors="replace").strip()
    return text or None


def _format_function_header(func_node: Node, source: bytes) -> str | None:
    if _is_non_public_member(_modifiers(func_node, source)):
        return None
    body = next((c for c in func_node.children if c.type == "function_body"), None)
    end_byte = body.start_byte if body is not None else func_node.end_byte
    text = source[func_node.start_byte : end_byte].decode("utf-8", errors="replace").strip()
    return text or None


def _delegates_to(node: Node, source: bytes, target_simple_name: str) -> bool:
    for child in node.children:
        if child.type != "delegation_specifiers":
            continue
        for spec in child.children:
            if spec.type != "delegation_specifier":
                continue
            text = node_text(spec, source).strip()
            head = text.split("<", 1)[0].split("(", 1)[0].strip()
            if head.rsplit(".", 1)[-1] == target_simple_name:
                return True
    return False


def _top_level_sealed_subtypes(entry: _IndexedType) -> list[Node]:
    if "sealed" not in _modifiers(entry.node, entry.source_bytes):
        return []
    subtypes: list[Node] = []
    for child in entry.root.children:
        if child is entry.node or child.type not in ("class_declaration", "object_declaration"):
            continue
        if _is_non_public_member(_modifiers(child, entry.source_bytes)):
            continue
        if _delegates_to(child, entry.source_bytes, entry.simple_name):
            subtypes.append(child)
    return subtypes


def _render_related_declaration(entry: _IndexedType) -> str:
    source = entry.source_bytes
    node = entry.node
    header = _declaration_header(node, source)
    mods = _modifiers(node, source)

    lines: list[str] = []
    enum_body = next((c for c in node.children if c.type == "enum_class_body"), None)
    class_body = _class_body_node(node)

    if enum_body is not None:
        entries = [
            node_text(child, source).strip()
            for child in enum_body.children
            if child.type == "enum_entry"
        ]
        if entries:
            lines.append(", ".join(entries))
    elif class_body is not None:
        for child in class_body.children:
            if child.type == "companion_object":
                continue
            if child.type in ("class_declaration", "object_declaration") and "sealed" in mods:
                if not _is_non_public_member(_modifiers(child, source)):
                    lines.append(_declaration_header(child, source))
            elif child.type == "property_declaration":
                prop_line = _format_property_header(child, source)
                if prop_line is not None:
                    lines.append(prop_line)
            elif child.type == "function_declaration":
                func_line = _format_function_header(child, source)
                if func_line is not None:
                    lines.append(func_line)

    sibling_subtypes = _top_level_sealed_subtypes(entry)
    lines.extend(_declaration_header(sub, source) for sub in sibling_subtypes)

    if not lines:
        rendered = header
    else:
        indented = "\n".join(f"    {line}" for line in lines)
        rendered = f"{header} {{\n{indented}\n}}"

    if len(rendered) > _DECLARATION_MAX_CHARS:
        return rendered[: _DECLARATION_MAX_CHARS - len(_ELLIPSIS)] + _ELLIPSIS
    return rendered


def _public_type_texts_from_indexed(entry: _IndexedType) -> list[str]:
    source = entry.source_bytes
    node = entry.node
    texts: list[str] = []
    mods = _modifiers(node, source)

    # Public constructor parameter types on non-private primary constructor.
    ctor = next((c for c in node.children if c.type == "primary_constructor"), None)
    if ctor is not None and not _is_non_public_member(_modifiers(ctor, source)):
        params_box = next((c for c in ctor.children if c.type == "class_parameters"), None)
        if params_box is not None:
            for cp in params_box.children:
                if cp.type == "class_parameter" and not _is_non_public_member(
                    _modifiers(cp, source)
                ):
                    t = _node_type_after_colon(cp, source)
                    if t is not None:
                        texts.append(t)

    body = _class_body_node(node)
    if body is not None:
        for child in body.children:
            if child.type == "companion_object":
                continue
            if child.type == "property_declaration" and not _is_non_public_member(
                _modifiers(child, source)
            ):
                var_decl = next(
                    (c for c in child.children if c.type == "variable_declaration"), None
                )
                if var_decl is not None:
                    t = _node_type_after_colon(var_decl, source)
                    if t is not None:
                        texts.append(t)
            elif child.type == "function_declaration" and not _is_non_public_member(
                _modifiers(child, source)
            ):
                params_box = next(
                    (c for c in child.children if c.type == "function_value_parameters"), None
                )
                if params_box is not None:
                    for param in params_box.children:
                        if param.type == "parameter":
                            t = _node_type_after_colon(param, source)
                            if t is not None:
                                texts.append(t)
                ret_info = _extract_return_type(child, source)
                if ret_info.return_type is not None:
                    texts.append(ret_info.return_type)
            elif (
                child.type == "class_declaration"
                and "sealed" in mods
                and not _is_non_public_member(_modifiers(child, source))
            ):
                sub_ctor = next(
                    (c for c in child.children if c.type == "primary_constructor"), None
                )
                if sub_ctor is not None and not _is_non_public_member(_modifiers(sub_ctor, source)):
                    sub_params = next(
                        (c for c in sub_ctor.children if c.type == "class_parameters"), None
                    )
                    if sub_params is not None:
                        for cp in sub_params.children:
                            if cp.type == "class_parameter" and not _is_non_public_member(
                                _modifiers(cp, source)
                            ):
                                t = _node_type_after_colon(cp, source)
                                if t is not None:
                                    texts.append(t)

    for subtype in _top_level_sealed_subtypes(entry):
        sub_ctor = next((c for c in subtype.children if c.type == "primary_constructor"), None)
        if sub_ctor is not None and not _is_non_public_member(_modifiers(sub_ctor, source)):
            sub_params = next((c for c in sub_ctor.children if c.type == "class_parameters"), None)
            if sub_params is not None:
                for cp in sub_params.children:
                    if cp.type == "class_parameter" and not _is_non_public_member(
                        _modifiers(cp, source)
                    ):
                        t = _node_type_after_colon(cp, source)
                        if t is not None:
                            texts.append(t)
    return texts


def _extract_related_types(
    project_root: Path,
    target_mod_dir: str,
    target_fqn: str,
    target_package: str,
    target_imports: _FileImports,
    members: _ExtractedMembers,
) -> list[RelatedType]:
    indexed = _index_project_types(project_root, target_mod_dir)
    if not indexed:
        return []

    direct_type_texts = [p.type for p in members.constructor_params]
    for func in members.functions:
        direct_type_texts.extend(p.type for p in func.parameters)
        if func.return_type is not None:
            direct_type_texts.append(func.return_type)
    for prop in members.state_properties:
        if prop.type is not None:
            direct_type_texts.append(prop.type)

    ordered_fqns: list[str] = []
    seen_fqns: set[str] = {target_fqn}

    direct_entries: list[_IndexedType] = []
    for ref in _extract_type_refs(direct_type_texts):
        resolved = _resolve_type_fqn(ref, target_package, target_imports, indexed)
        if resolved is not None and resolved not in seen_fqns:
            seen_fqns.add(resolved)
            ordered_fqns.append(resolved)
            direct_entries.append(indexed[resolved])
            if len(ordered_fqns) >= _MAX_RELATED_TYPES:
                break

    # 1-hop expansion over public signatures and nested sealed subtype parameters.
    if len(ordered_fqns) < _MAX_RELATED_TYPES:
        for entry in direct_entries:
            hop_texts = _public_type_texts_from_indexed(entry)
            for ref in _extract_type_refs(hop_texts):
                resolved = _resolve_type_fqn(ref, entry.package, entry.imports, indexed)
                if resolved is not None and resolved not in seen_fqns:
                    seen_fqns.add(resolved)
                    ordered_fqns.append(resolved)
                    if len(ordered_fqns) >= _MAX_RELATED_TYPES:
                        break
            if len(ordered_fqns) >= _MAX_RELATED_TYPES:
                break

    return [
        RelatedType(
            name=fqn,
            source_file=indexed[fqn].source_file,
            declaration=_render_related_declaration(indexed[fqn]),
        )
        for fqn in ordered_fqns
    ]


def _resolve_existing_test_file(
    project_root: Path,
    mod_path: Path,
    target: TargetLocation,
    package: str,
    class_name: str,
) -> str | None:
    expected_name = f"{class_name}Test.kt"
    pkg_path = Path(*package.split("."))
    direct = project_root / target.test_source_root / pkg_path / expected_name
    if is_confined_file(direct, project_root):
        rel_posix = direct.resolve().relative_to(project_root).as_posix()
        return rel_posix if len(rel_posix) <= PATH_MAX_CHARS else None

    test_root = mod_path / "src" / "test"
    if not is_confined_dir(test_root, project_root):
        return None

    matches: list[str] = []
    for path in sorted(test_root.rglob(expected_name)):
        if not is_confined_file(path, project_root):
            continue
        rel = path.resolve().relative_to(project_root)
        if "androidTest" in rel.parts:
            continue
        rel_posix = rel.as_posix()
        if len(rel_posix) <= PATH_MAX_CHARS:
            matches.append(rel_posix)
    return matches[0] if len(matches) == 1 else None


def _has_use_junit_platform(root: Node, source: bytes) -> bool:
    stack: list[Node] = [root]
    while stack:
        node = stack.pop()
        if node.type == "call_expression" and node.children:
            if call_name(node, source) == "useJUnitPlatform":
                return True
            callee = node.children[0]
            if callee.type == "navigation_expression" and len(callee.children) >= 3:
                member = callee.children[-1]
                if member.type == "identifier" and node_text(member, source) == "useJUnitPlatform":
                    return True
        stack.extend(node.children)
    return False


def _extract_dependency_coords(
    arg_node: Node,
    source: bytes,
    catalog_libraries: dict[str, str],
    catalog_bundles: dict[str, list[str]],
) -> list[str]:
    # Unwrap platform(...) / enforcedPlatform(...) — BOMs alone do not provide test libraries.
    if arg_node.type == "call_expression":
        name = call_name(arg_node, source)
        if name in _PLATFORM_HELPERS:
            return []
        if name == "kotlin":
            module = single_string_arg(arg_node, source)
            if module is not None:
                return [f"org.jetbrains.kotlin:kotlin-{module}"]
        return []

    if arg_node.type == "string_literal":
        literal = extract_plain_string(arg_node, source)
        if literal is None:
            return []
        parts = literal.split(":")
        if len(parts) >= 2 and parts[0].strip() and parts[1].strip():
            return [f"{parts[0].strip()}:{parts[1].strip()}"]
        return []

    chain = extract_navigation_chain(arg_node, source)
    if chain is not None and chain.startswith("libs.bundles."):
        bundle_key = normalize_catalog_key(chain.removeprefix("libs.bundles."))
        return [
            catalog_libraries[lib_key]
            for lib_key in catalog_bundles.get(bundle_key, [])
            if lib_key in catalog_libraries
        ]
    if chain is not None and chain.startswith("libs."):
        lib_key = normalize_catalog_key(chain.removeprefix("libs."))
        if lib_key in catalog_libraries:
            return [catalog_libraries[lib_key]]
    return []


def _coords_to_libraries(coords: set[str], use_junit_platform: bool) -> list[TestLibrary]:
    found: set[TestLibrary] = set()
    for coord in coords:
        if coord in (
            "org.junit.jupiter:junit-jupiter",
            "org.junit.jupiter:junit-jupiter-api",
            "org.jetbrains.kotlin:kotlin-test-junit5",
        ):
            found.add(TestLibrary.JUNIT5)
        elif coord in ("junit:junit", "org.jetbrains.kotlin:kotlin-test-junit"):
            found.add(TestLibrary.JUNIT4)
        elif coord == "org.jetbrains.kotlin:kotlin-test":
            found.add(TestLibrary.JUNIT5 if use_junit_platform else TestLibrary.JUNIT4)
        elif coord in ("io.mockk:mockk", "io.mockk:mockk-jvm", "io.mockk:mockk-android"):
            found.add(TestLibrary.MOCKK)
        elif coord == "app.cash.turbine:turbine":
            found.add(TestLibrary.TURBINE)
        elif coord == "org.jetbrains.kotlinx:kotlinx-coroutines-test":
            found.add(TestLibrary.KOTLINX_COROUTINES_TEST)

    return [lib for lib in TestLibrary if lib in found]


def _detect_test_libraries(mod_path: Path, project_root: Path) -> list[TestLibrary]:
    build_file = mod_path / "build.gradle.kts"
    if not is_confined_file(build_file, project_root):
        return []
    source = build_file.read_bytes()
    root = parse_kotlin(source)
    catalog = load_version_catalog(project_root)
    use_junit_platform = _has_use_junit_platform(root, source)

    coords: set[str] = set()
    for child in root.children:
        if child.type != "call_expression" or call_name(child, source) != "dependencies":
            continue
        body = annotated_lambda_body(child)
        if body is None:
            continue
        for stmt in body:
            if stmt.type != "call_expression":
                continue
            config = call_name(stmt, source)
            if config not in _UNIT_TEST_CONFIGS:
                continue
            group = named_string_arg(stmt, source, "group")
            artifact = named_string_arg(stmt, source, "name")
            if group is not None and artifact is not None:
                coords.add(f"{group}:{artifact}")
                continue
            args = value_arguments(stmt)
            if not args or len(args[0].children) != 1:
                continue
            coords.update(
                _extract_dependency_coords(
                    args[0].children[0],
                    source,
                    catalog.libraries,
                    catalog.bundles,
                )
            )

    return _coords_to_libraries(coords, use_junit_platform)


def _analyze_target_sync(
    project_dir: Path, target: TargetLocation
) -> TargetClassContext | AgentError:
    project_root = project_dir.resolve()
    source_path = project_root / target.source_file
    if not is_confined_file(source_path, project_root):
        return _error(
            AgentErrorCode.NO_TARGET_CLASS,
            f"Target source file is missing or outside project root: {target.source_file!r}",
        )

    raw_bytes = source_path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    try:
        full_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return _error(
            AgentErrorCode.SOURCE_SYNTAX_ERROR,
            f"Target source file is not valid UTF-8: {exc}",
        )

    if not full_text.strip():
        return _error(
            AgentErrorCode.NO_TARGET_CLASS,
            f"Target source file is empty: {target.source_file!r}",
        )

    root = parse_kotlin(raw_bytes)
    if root.has_error:
        locations = _collect_syntax_locations(root, raw_bytes, target.source_file)
        return _error(
            AgentErrorCode.SOURCE_SYNTAX_ERROR,
            f"Kotlin syntax error in {target.source_file!r}",
            locations=locations,
        )

    package = _extract_package(root, raw_bytes)
    if package is None:
        return _error(
            AgentErrorCode.NO_TARGET_CLASS,
            f"Missing or invalid package declaration in {target.source_file!r}",
        )

    stem = Path(target.source_file).stem
    candidate = _select_target_declaration(root, raw_bytes, stem)
    if candidate is None:
        return _error(
            AgentErrorCode.NO_TARGET_CLASS,
            f"No unambiguous target class declaration found in {target.source_file!r}",
        )

    if len(full_text) <= _SOURCE_CODE_MAX_CHARS:
        source_code = full_text
    else:
        excerpt = _build_source_excerpt(root, raw_bytes, candidate.node)
        if len(excerpt) > _SOURCE_CODE_MAX_CHARS:
            return _error(
                AgentErrorCode.SOURCE_TOO_LARGE,
                f"Target class excerpt exceeds {_SOURCE_CODE_MAX_CHARS} characters "
                f"({len(excerpt)} chars) in {target.source_file!r}",
            )
        source_code = excerpt

    imports = _extract_imports(root, raw_bytes)
    members = _extract_members(candidate.node, raw_bytes, candidate.kind)
    mod_dir = module_dir(target.source_file, "main")
    mod_path = project_root / mod_dir if mod_dir else project_root

    related_types = _extract_related_types(
        project_root=project_root,
        target_mod_dir=mod_dir,
        target_fqn=f"{package}.{candidate.name}",
        target_package=package,
        target_imports=imports,
        members=members,
    )
    existing_test_file = _resolve_existing_test_file(
        project_root=project_root,
        mod_path=mod_path,
        target=target,
        package=package,
        class_name=candidate.name,
    )
    test_libraries = _detect_test_libraries(mod_path, project_root)

    return TargetClassContext(
        module=target.module,
        module_kind=target.module_kind,
        source_file=target.source_file,
        package=package,
        class_name=candidate.name,
        class_kind=candidate.kind,
        source_code=source_code,
        constructor_params=members.constructor_params,
        functions=members.functions,
        state_properties=members.state_properties,
        related_types=related_types,
        existing_test_file=existing_test_file,
        test_libraries=test_libraries,
    )


async def analyze_target(
    project_dir: Path, target: TargetLocation
) -> TargetClassContext | AgentError:
    """Extract a ``TargetClassContext`` from ``target`` inside ``project_dir``."""
    return await asyncio.to_thread(_analyze_target_sync, project_dir, target)
