"""Live LLM end-to-end test (excluded by default; run with ``-m llm``)."""

from pathlib import Path

import pytest

from gradle_healer.graph import create_agent_deps, run_agent
from tests.core.user_view_model import SOURCE_FILE


@pytest.mark.llm
async def test_graph_with_real_llm(sandbox_project: Path) -> None:
    deps = create_agent_deps()
    final_state = await run_agent(sandbox_project, SOURCE_FILE, deps=deps)

    assert "error" not in final_state
    assert final_state["build_result"].success is True
