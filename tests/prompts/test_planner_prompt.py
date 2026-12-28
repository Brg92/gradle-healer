"""Offline unit tests for gradle_healer.prompts.planner."""

import json

from langchain_core.messages import HumanMessage, SystemMessage

from gradle_healer.core.schemas import ModuleKind, TargetClassContext
from gradle_healer.core.state import TargetLocation
from gradle_healer.prompts import PLANNER_PROMPT_VERSION, build_planner_messages
from tests.core.user_view_model import SOURCE_FILE, context_data


def _target() -> TargetLocation:
    return TargetLocation(
        module=":core",
        module_kind=ModuleKind.JVM,
        source_file=SOURCE_FILE,
        test_source_root="core/src/test/kotlin",
    )


def _extract_facts_json(human_content: str) -> dict[str, object]:
    marker_start = "```json\n"
    marker_end = "\n```"
    start = human_content.index(marker_start) + len(marker_start)
    end = human_content.index(marker_end, start)
    loaded = json.loads(human_content[start:end])
    assert isinstance(loaded, dict)
    return loaded


def test_prompt_version() -> None:
    assert PLANNER_PROMPT_VERSION == "planner-v1"


def test_build_planner_messages_structure_and_facts() -> None:
    target = _target()
    context = TargetClassContext.model_validate(context_data())

    messages = build_planner_messages(target, context)
    assert len(messages) == 2
    system_msg, human_msg = messages
    assert isinstance(system_msg, SystemMessage)
    assert isinstance(human_msg, HumanMessage)
    assert isinstance(system_msg.content, str)
    assert isinstance(human_msg.content, str)

    assert "untrusted" in system_msg.content.lower()
    assert "<kotlin_source>" in system_msg.content
    assert "null" in system_msg.content
    assert "mockk" in system_msg.content
    assert "turbine" in system_msg.content
    assert "kotlinx_coroutines_test" in system_msg.content
    assert "happy_path" in system_msg.content

    facts = _extract_facts_json(human_msg.content)
    assert "source_code" not in facts
    assert facts["test_source_root"] == "core/src/test/kotlin"
    assert facts["test_package_dir"] == "com/example/sandbox"
    assert facts["default_test_file"] == (
        "core/src/test/kotlin/com/example/sandbox/UserViewModelTest.kt"
    )

    assert f"<kotlin_source>\n{context.source_code}\n</kotlin_source>" in human_msg.content


def test_build_planner_messages_adapts_when_existing_test_file_present() -> None:
    target = _target()
    existing = "core/src/test/kotlin/com/example/sandbox/UserViewModelTest.kt"
    context = TargetClassContext.model_validate(context_data(existing_test_file=existing))

    messages = build_planner_messages(target, context)
    system_msg, human_msg = messages
    assert isinstance(system_msg.content, str)
    assert isinstance(human_msg.content, str)

    assert existing in system_msg.content
    assert "UserViewModelGeneratedTest" in system_msg.content

    facts = _extract_facts_json(human_msg.content)
    assert "default_test_file" not in facts
    assert facts["existing_test_file"] == existing
