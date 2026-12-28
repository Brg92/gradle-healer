"""Integration tests running the full LangGraph pipeline against real Gradle."""

from pathlib import Path

import pytest

from gradle_healer.core.config import Settings
from gradle_healer.core.schemas import CodePatchPlan, FailureKind
from gradle_healer.graph import AgentDeps, run_agent
from gradle_healer.tools.build_check import check_build
from tests.core.user_view_model import SOURCE_FILE, plan_data
from tests.fakes import ScriptedChatModel, text_reply, tool_call_reply

_GREEN_USER_VIEW_MODEL_TEST = """\
```kotlin
package com.example.sandbox

import app.cash.turbine.test
import io.mockk.coEvery
import io.mockk.mockk
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.test.runTest
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test

class UserViewModelTest {

    private val getUser: GetUserUseCase = mockk()
    private val user42 = User(id = "42", name = "Ada", email = "ada@example.com")
    private val user99 = User(id = "99", name = "Grace", email = "grace@example.com")

    @Test
    fun `load emits Success when the use case returns a user`() = runTest {
        coEvery { getUser("42") } returns user42
        val viewModel = UserViewModel(getUser, backgroundScope)

        viewModel.state.test {
            assertEquals(UiState.Loading, awaitItem())
            viewModel.load("42")
            assertEquals(UiState.Success(user42), awaitItem())
            cancelAndIgnoreRemainingEvents()
        }
    }

    @Test
    fun `load emits Error with the exception message when the use case throws`() = runTest {
        coEvery { getUser("42") } throws IllegalStateException("boom")
        val viewModel = UserViewModel(getUser, backgroundScope)

        viewModel.state.test {
            assertEquals(UiState.Loading, awaitItem())
            viewModel.load("42")
            assertEquals(UiState.Error("boom"), awaitItem())
            cancelAndIgnoreRemainingEvents()
        }
    }

    @Test
    fun `load cancels the previous request when called again`() = runTest {
        val first = CompletableDeferred<User>()
        coEvery { getUser("1") } coAnswers { first.await() }
        coEvery { getUser("2") } returns user99
        val viewModel = UserViewModel(getUser, backgroundScope)

        viewModel.state.test {
            assertEquals(UiState.Loading, awaitItem())
            viewModel.load("1")
            testScheduler.runCurrent()
            assertTrue(first.isActive)
            viewModel.load("2")
            assertEquals(UiState.Success(user99), awaitItem())
            cancelAndIgnoreRemainingEvents()
        }
    }

    @Test
    fun `state starts as Loading`() = runTest {
        val viewModel = UserViewModel(getUser, backgroundScope)
        assertEquals(UiState.Loading, viewModel.state.value)
    }
}
```
"""

_COMPILE_ERROR_USER_VIEW_MODEL_TEST = """\
```kotlin
package com.example.sandbox

import org.junit.jupiter.api.Test

class UserViewModelTest {

    @Test
    fun `load emits Success when the use case returns a user`() {
        unresolvedSymbol()
    }

    @Test
    fun `load emits Error with the exception message when the use case throws`() {
    }

    @Test
    fun `load cancels the previous request when called again`() {
    }

    @Test
    fun `state starts as Loading`() {
    }
}
```
"""


@pytest.mark.integration
async def test_graph_green_end_to_end(sandbox_project: Path) -> None:
    model = ScriptedChatModel(
        messages=iter(
            [tool_call_reply(CodePatchPlan, plan_data()), text_reply(_GREEN_USER_VIEW_MODEL_TEST)]
        )
    )
    deps = AgentDeps(model=model, build=check_build, settings=Settings())

    final_state = await run_agent(sandbox_project, SOURCE_FILE, deps=deps)

    assert "error" not in final_state
    assert final_state["build_result"].success is True


@pytest.mark.integration
async def test_graph_compile_error_is_build_result_data(sandbox_project: Path) -> None:
    model = ScriptedChatModel(
        messages=iter(
            [
                tool_call_reply(CodePatchPlan, plan_data()),
                text_reply(_COMPILE_ERROR_USER_VIEW_MODEL_TEST),
            ]
        )
    )
    deps = AgentDeps(model=model, build=check_build, settings=Settings())

    final_state = await run_agent(sandbox_project, SOURCE_FILE, deps=deps)

    assert "error" not in final_state
    assert final_state["build_result"].failure_kind is FailureKind.COMPILE_ERROR
    assert final_state["build_result"].errors
