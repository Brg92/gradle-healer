"""Shared repair context, pruned build JSON, and bounded unified diff helpers."""

import difflib
import json
from dataclasses import dataclass

from gradle_healer.core.schemas import BuildResult, ReflectionFeedback
from gradle_healer.core.state import GeneratedTest

DIFF_MAX_CHARS = 6_000
GENERATED_TEST_PROMPT_MAX_CHARS = 20_000
_DIFF_TRUNCATION_SUFFIX = "\n… [diff truncated]"
_CODE_TRUNCATION_SUFFIX = "\n… [test truncated]"


@dataclass(frozen=True, slots=True)
class RepairContext:
    """Context passed from Reflector/Verifier into a Coder repair attempt."""

    attempt: int
    current_test: GeneratedTest
    build_result: BuildResult
    reflection: ReflectionFeedback
    previous_test: GeneratedTest | None = None


def pruned_build_json(build_result: BuildResult) -> str:
    """Serialize ``build_result`` without ``stdout`` or ``stderr``."""
    payload = build_result.model_dump(mode="json", exclude={"stdout", "stderr"})
    return json.dumps(payload, indent=2, sort_keys=False)


def compute_unified_diff(
    current_test: GeneratedTest,
    previous_test: GeneratedTest | None,
    *,
    max_chars: int = DIFF_MAX_CHARS,
) -> str:
    """Return a bounded unified diff between ``previous_test`` and ``current_test``."""
    if previous_test is None:
        from_lines: list[str] = []
        from_file = "/dev/null"
    else:
        from_lines = previous_test.content.splitlines(keepends=True)
        from_file = f"a/{previous_test.path}"
    to_lines = current_test.content.splitlines(keepends=True)
    to_file = f"b/{current_test.path}"

    diff = "".join(
        difflib.unified_diff(
            from_lines,
            to_lines,
            fromfile=from_file,
            tofile=to_file,
        )
    )
    if not diff:
        return "(no changes from previous attempt)"
    if len(diff) > max_chars:
        limit = max(0, max_chars - len(_DIFF_TRUNCATION_SUFFIX))
        return diff[:limit] + _DIFF_TRUNCATION_SUFFIX
    return diff


def format_generated_test(
    content: str,
    *,
    numbered: bool,
    max_chars: int = GENERATED_TEST_PROMPT_MAX_CHARS,
) -> str:
    """Format generated Kotlin test content, optionally with 1-based line numbers."""
    if numbered:
        rendered = "\n".join(
            f"{index}: {line}" for index, line in enumerate(content.splitlines(), start=1)
        )
    else:
        rendered = content
    if len(rendered) > max_chars:
        limit = max(0, max_chars - len(_CODE_TRUNCATION_SUFFIX))
        return rendered[:limit] + _CODE_TRUNCATION_SUFFIX
    return rendered
