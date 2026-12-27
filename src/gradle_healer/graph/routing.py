"""Pure routing functions for the GradleHealer LangGraph pipeline (Decision D19)."""

from typing import Literal

from gradle_healer.core.state import AgentState

RouteOutcome = Literal["error", "ok"]


def route_on_error(state: AgentState) -> RouteOutcome:
    """Return ``'error'`` if the preceding node recorded an AgentError, otherwise ``'ok'``."""
    return "error" if "error" in state else "ok"
