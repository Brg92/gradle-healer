"""Thin async LangGraph nodes delegating work to analysis, generation, and tools (D13)."""

from dataclasses import dataclass

from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.runtime import Runtime

from gradle_healer.analysis import analyze_target, ingest_target
from gradle_healer.core.config import Settings
from gradle_healer.core.state import AgentError, AgentState, AgentStateUpdate
from gradle_healer.generation import generate_test_file, plan_tests
from gradle_healer.tools.build_check import BuildChecker, verify_tests


@dataclass(frozen=True, slots=True)
class AgentDeps:
    """Runtime dependencies injected into LangGraph nodes via ``context_schema``."""

    model: BaseChatModel
    build: BuildChecker
    settings: Settings


async def ingestion_node(state: AgentState, runtime: Runtime[AgentDeps]) -> AgentStateUpdate:
    """Resolve ``target_file`` into a Gradle ``TargetLocation`` or record an ``AgentError``."""
    _ = runtime
    result = await ingest_target(state["project_dir"], state["target_file"])
    if isinstance(result, AgentError):
        return {"error": result}
    return {"target": result}


async def analyzer_node(state: AgentState, runtime: Runtime[AgentDeps]) -> AgentStateUpdate:
    """Extract ``TargetClassContext`` from the ingested target or record an ``AgentError``."""
    _ = runtime
    result = await analyze_target(state["project_dir"], state["target"])
    if isinstance(result, AgentError):
        return {"error": result}
    return {"context": result}


async def planner_node(state: AgentState, runtime: Runtime[AgentDeps]) -> AgentStateUpdate:
    """Produce a validated ``CodePatchPlan`` or record an ``AgentError``."""
    result = await plan_tests(runtime.context.model, state["target"], state["context"])
    if isinstance(result, AgentError):
        return {"error": result}
    return {"plan": result}


async def coder_node(state: AgentState, runtime: Runtime[AgentDeps]) -> AgentStateUpdate:
    """Generate and write a verified Kotlin test file or record an ``AgentError``."""
    result = await generate_test_file(
        state["project_dir"],
        runtime.context.model,
        state["target"],
        state["context"],
        state["plan"],
    )
    if isinstance(result, AgentError):
        return {"error": result}
    return {"generated_test": result}


async def verifier_node(state: AgentState, runtime: Runtime[AgentDeps]) -> AgentStateUpdate:
    """Run Gradle verification and store the ``BuildResult`` as data (Decision D20)."""
    result = await verify_tests(
        runtime.context.build,
        project_dir=state["project_dir"],
        target=state["target"],
        context=state["context"],
        plan=state["plan"],
        timeout_seconds=runtime.context.settings.build_timeout_seconds,
    )
    return {"build_result": result}
