"""Scripted offline chat model fake supporting structured output via bind_tools."""

from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.callbacks.manager import CallbackManagerForLLMRun
from langchain_core.language_models.base import LanguageModelInput
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatResult
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from pydantic import BaseModel, PrivateAttr


class ScriptedChatModel(GenericFakeChatModel):
    """Fake chat model that replays scripted ``AIMessage`` replies and records invocations."""

    _calls: list[list[BaseMessage]] = PrivateAttr(default_factory=list)
    _bound_tools: list[Any] = PrivateAttr(default_factory=list)

    @property
    def calls(self) -> list[list[BaseMessage]]:
        return self._calls

    @property
    def bound_tools(self) -> list[Any]:
        return self._bound_tools

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        self._calls.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        self._bound_tools.extend(tools)
        return self


def tool_call_reply(
    schema: type[BaseModel] | str,
    args: dict[str, Any],
    *,
    tool_call_id: str = "call_1",
    content: str = "",
    response_metadata: dict[str, Any] | None = None,
) -> AIMessage:
    """Build an ``AIMessage`` carrying a single tool call for ``schema``."""
    name = schema if isinstance(schema, str) else schema.__name__
    return AIMessage(
        content=content,
        tool_calls=[{"name": name, "args": args, "id": tool_call_id, "type": "tool_call"}],
        response_metadata=response_metadata or {},
    )


def text_reply(
    text: str,
    *,
    response_metadata: dict[str, Any] | None = None,
) -> AIMessage:
    """Build a plain-text ``AIMessage`` with no tool calls."""
    return AIMessage(content=text, response_metadata=response_metadata or {})
