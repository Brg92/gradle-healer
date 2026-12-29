"""LangGraph builder, checkpointer serializer setup, and run helper (D13, D18, D19, D21)."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from gradle_healer.core.config import load_settings, resolve_chat_model
from gradle_healer.core.state import AgentStage, AgentState
from gradle_healer.graph.nodes import (
    AgentDeps,
    analyzer_node,
    coder_node,
    ingestion_node,
    planner_node,
    verifier_node,
)
from gradle_healer.graph.routing import route_on_error
from gradle_healer.tools.build_check import BuildChecker, check_build

_ALLOWED_MSGPACK_MODULES: tuple[tuple[str, str], ...] = (
    # Core schemas (models and enums)
    ("gradle_healer.core.schemas", "BuildResult"),
    ("gradle_healer.core.schemas", "ClassKind"),
    ("gradle_healer.core.schemas", "CodePatchPlan"),
    ("gradle_healer.core.schemas", "CompilationError"),
    ("gradle_healer.core.schemas", "FailedTestError"),
    ("gradle_healer.core.schemas", "FailureKind"),
    ("gradle_healer.core.schemas", "FunctionSignature"),
    ("gradle_healer.core.schemas", "ModuleKind"),
    ("gradle_healer.core.schemas", "Parameter"),
    ("gradle_healer.core.schemas", "PlannedTestCase"),
    ("gradle_healer.core.schemas", "PropertySignature"),
    ("gradle_healer.core.schemas", "ReflectionCategory"),
    ("gradle_healer.core.schemas", "ReflectionFeedback"),
    ("gradle_healer.core.schemas", "RelatedType"),
    ("gradle_healer.core.schemas", "SourceLocation"),
    ("gradle_healer.core.schemas", "TargetClassContext"),
    ("gradle_healer.core.schemas", "TestCategory"),
    ("gradle_healer.core.schemas", "TestLibrary"),
    # Core state (models and enums)
    ("gradle_healer.core.state", "AgentError"),
    ("gradle_healer.core.state", "AgentErrorCode"),
    ("gradle_healer.core.state", "AgentStage"),
    ("gradle_healer.core.state", "FileRollbackOutcome"),
    ("gradle_healer.core.state", "GeneratedTest"),
    ("gradle_healer.core.state", "RollbackBackend"),
    ("gradle_healer.core.state", "RollbackResult"),
    ("gradle_healer.core.state", "TargetLocation"),
    ("gradle_healer.core.state", "TouchedFile"),
    # Core validation (models and enums)
    ("gradle_healer.core.validation", "PlanIssue"),
    ("gradle_healer.core.validation", "PlanIssueCode"),
    # Path types stored in AgentState.project_dir
    ("pathlib", "Path"),
    ("pathlib", "PosixPath"),
    ("pathlib", "WindowsPath"),
)


def create_checkpointer() -> InMemorySaver:
    """Create an ``InMemorySaver`` with all GradleHealer state types explicitly allowed (D18)."""
    serde = JsonPlusSerializer(allowed_msgpack_modules=_ALLOWED_MSGPACK_MODULES)
    return InMemorySaver(serde=serde)


def create_agent_deps(
    environ: Mapping[str, str] | None = None,
    *,
    build: BuildChecker = check_build,
) -> AgentDeps:
    """Load settings and resolve the chat model, failing fast on invalid config or keys (D21)."""
    settings = load_settings(environ)
    model = resolve_chat_model(settings, environ)
    return AgentDeps(model=model, build=build, settings=settings)


def build_graph(
    checkpointer: BaseCheckpointSaver[Any] | None = None,
) -> CompiledStateGraph[AgentState, AgentDeps, AgentState, AgentState]:
    """Build and compile the linear Sprint 2 LangGraph pipeline with stop-on-error edges."""
    saver: BaseCheckpointSaver[Any] = (
        create_checkpointer() if checkpointer is None else checkpointer
    )
    builder = StateGraph(AgentState, context_schema=AgentDeps)

    builder.add_node(AgentStage.INGESTION.value, ingestion_node)
    builder.add_node(AgentStage.ANALYZER.value, analyzer_node)
    builder.add_node(AgentStage.PLANNER.value, planner_node)
    builder.add_node(AgentStage.CODER.value, coder_node)
    builder.add_node(AgentStage.VERIFIER.value, verifier_node)

    builder.add_edge(START, AgentStage.INGESTION.value)
    builder.add_conditional_edges(
        AgentStage.INGESTION.value,
        route_on_error,
        {"error": END, "ok": AgentStage.ANALYZER.value},
    )
    builder.add_conditional_edges(
        AgentStage.ANALYZER.value,
        route_on_error,
        {"error": END, "ok": AgentStage.PLANNER.value},
    )
    builder.add_conditional_edges(
        AgentStage.PLANNER.value,
        route_on_error,
        {"error": END, "ok": AgentStage.CODER.value},
    )
    builder.add_conditional_edges(
        AgentStage.CODER.value,
        route_on_error,
        {"error": END, "ok": AgentStage.VERIFIER.value},
    )
    builder.add_edge(AgentStage.VERIFIER.value, END)

    return builder.compile(checkpointer=saver)


async def run_agent(
    project_dir: Path,
    target_file: str,
    *,
    deps: AgentDeps,
    thread_id: str | None = None,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
) -> AgentState:
    """Compile and run the GradleHealer pipeline for a single target file."""
    graph = build_graph(checkpointer=checkpointer)
    resolved_thread_id = uuid4().hex if thread_id is None else thread_id
    final_state = await graph.ainvoke(
        {"project_dir": project_dir, "target_file": target_file},
        config={"configurable": {"thread_id": resolved_thread_id}},
        context=deps,
    )
    return cast(AgentState, final_state)
