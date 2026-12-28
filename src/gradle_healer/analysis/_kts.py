"""Shared internal helpers for tree-sitter-kotlin parsing, confinement, and version catalogs."""

import tomllib
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Language, Node, Parser
from tree_sitter_kotlin import language as kotlin_language

_KOTLIN_LANGUAGE = Language(kotlin_language())
COMMENT_NODE_TYPES = frozenset({"line_comment", "block_comment"})


def non_comment_children(node: Node) -> list[Node]:
    return [child for child in node.children if child.type not in COMMENT_NODE_TYPES]


@dataclass(frozen=True, slots=True)
class VersionCatalog:
    """Normalized entries extracted from ``gradle/libs.versions.toml``."""

    plugins: dict[str, str]
    libraries: dict[str, str]
    bundles: dict[str, list[str]]


def is_confined_file(path: Path, project_root: Path) -> bool:
    resolved = path.resolve()
    return resolved.is_relative_to(project_root) and resolved.is_file()


def is_confined_dir(path: Path, project_root: Path) -> bool:
    resolved = path.resolve()
    return resolved.is_relative_to(project_root) and resolved.is_dir()


def parse_kotlin(source: bytes) -> Node:
    parser = Parser(_KOTLIN_LANGUAGE)
    return parser.parse(source).root_node


def node_text(node: Node, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def extract_plain_string(node: Node, source: bytes) -> str | None:
    """Return the text of a plain Kotlin string literal, or None if interpolated."""
    if node.type != "string_literal":
        return None
    parts: list[str] = []
    for child in node.children:
        if child.type in ('"', '"""'):
            continue
        if child.type == "string_content":
            text = node_text(child, source)
            if "$" in text:
                return None
            parts.append(text)
        else:
            # Rejects interpolation (${...}) and any unexpected child nodes.
            return None
    return "".join(parts)


def call_name(call_node: Node, source: bytes) -> str | None:
    if call_node.type != "call_expression":
        return None
    children = non_comment_children(call_node)
    callee = children[0] if children else None
    if callee is None or callee.type != "identifier":
        return None
    return node_text(callee, source)


def value_arguments(call_node: Node) -> list[Node]:
    for child in call_node.children:
        if child.type == "value_arguments":
            return [arg for arg in child.children if arg.type == "value_argument"]
    return []


def annotated_lambda_body(call_node: Node) -> list[Node] | None:
    for child in call_node.children:
        if child.type == "annotated_lambda":
            for inner in child.children:
                if inner.type == "lambda_literal":
                    return list(inner.children)
    return None


def single_string_arg(call_node: Node, source: bytes) -> str | None:
    args = value_arguments(call_node)
    if len(args) != 1:
        return None
    children = non_comment_children(args[0])
    if len(children) != 1:
        return None
    return extract_plain_string(children[0], source)


def named_string_arg(call_node: Node, source: bytes, name: str) -> str | None:
    for arg in value_arguments(call_node):
        children = non_comment_children(arg)
        if (
            len(children) == 3
            and children[0].type == "identifier"
            and node_text(children[0], source) == name
            and children[1].type == "="
        ):
            return extract_plain_string(children[2], source)
    return None


def extract_navigation_chain(node: Node, source: bytes) -> str | None:
    if node.type == "identifier":
        return node_text(node, source)
    children = non_comment_children(node)
    if node.type == "navigation_expression" and len(children) >= 3:
        head = extract_navigation_chain(children[0], source)
        member = children[2]
        if head is not None and children[1].type == "." and member.type == "identifier":
            return f"{head}.{node_text(member, source)}"
    return None


def normalize_catalog_key(key: str) -> str:
    return key.replace("-", ".").replace("_", ".")


def _parse_catalog_plugins(section: object) -> dict[str, str]:
    if not isinstance(section, dict):
        return {}
    resolved: dict[str, str] = {}
    for key, value in section.items():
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
        resolved[normalize_catalog_key(key)] = plugin_id
    return resolved


def _parse_catalog_libraries(section: object) -> dict[str, str]:
    """Map normalized library keys to ``group:artifact`` coordinates."""
    if not isinstance(section, dict):
        return {}
    resolved: dict[str, str] = {}
    for key, value in section.items():
        if not isinstance(key, str):
            continue
        coord: str | None = None
        if isinstance(value, str):
            parts = value.split(":")
            if len(parts) >= 2 and parts[0].strip() and parts[1].strip():
                coord = f"{parts[0].strip()}:{parts[1].strip()}"
        elif isinstance(value, dict):
            module = value.get("module")
            if isinstance(module, str):
                parts = module.split(":")
                if len(parts) >= 2 and parts[0].strip() and parts[1].strip():
                    coord = f"{parts[0].strip()}:{parts[1].strip()}"
            else:
                group = value.get("group")
                name = value.get("name")
                if (
                    isinstance(group, str)
                    and isinstance(name, str)
                    and group.strip()
                    and name.strip()
                ):
                    coord = f"{group.strip()}:{name.strip()}"
        if coord is not None:
            resolved[normalize_catalog_key(key)] = coord
    return resolved


def _parse_catalog_bundles(section: object) -> dict[str, list[str]]:
    if not isinstance(section, dict):
        return {}
    resolved: dict[str, list[str]] = {}
    for key, value in section.items():
        if not isinstance(key, str) or not isinstance(value, list):
            continue
        members = [normalize_catalog_key(item) for item in value if isinstance(item, str)]
        resolved[normalize_catalog_key(key)] = members
    return resolved


def load_version_catalog(project_root: Path) -> VersionCatalog:
    """Load ``gradle/libs.versions.toml`` if confined and valid TOML."""
    catalog_file = project_root / "gradle" / "libs.versions.toml"
    if not is_confined_file(catalog_file, project_root):
        return VersionCatalog(plugins={}, libraries={}, bundles={})
    try:
        with catalog_file.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError:
        return VersionCatalog(plugins={}, libraries={}, bundles={})

    return VersionCatalog(
        plugins=_parse_catalog_plugins(data.get("plugins")),
        libraries=_parse_catalog_libraries(data.get("libraries")),
        bundles=_parse_catalog_bundles(data.get("bundles")),
    )
