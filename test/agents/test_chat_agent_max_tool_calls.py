# ========= Copyright 2023-2026 @ CAMEL-AI.org. All Rights Reserved. =========
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ========= Copyright 2023-2026 @ CAMEL-AI.org. All Rights Reserved. =========
"""Tests for ChatAgent max_tool_calls behavior."""

import asyncio
import inspect
from typing import Literal
from unittest.mock import AsyncMock, MagicMock

import pytest
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionMessage,
    ChatCompletionMessageFunctionToolCall,
)
from openai.types.chat.chat_completion import Choice
from openai.types.chat.chat_completion_message_function_tool_call import (
    Function,
)
from openai.types.completion_usage import CompletionUsage

from camel.agents import ChatAgent
from camel.models.base_model import BaseModelBackend
from camel.models.stub_model import StubTokenCounter
from camel.toolkits import FunctionTool
from camel.types import ModelType


class DummyToolModel(BaseModelBackend):
    """Minimal local model backend for deterministic ChatAgent tests.

    Mirrors the ``StubModel`` convention used elsewhere in the test suite:
    ``run``/``arun`` are mocked per-test with synthetic ``ChatCompletion``
    objects, and the token counter lazily falls back to the lightweight,
    offline ``StubTokenCounter`` so no network access or real tokenizer is
    required.
    """

    @property
    def token_counter(self):
        if not self._token_counter:
            self._token_counter = StubTokenCounter()
        return self._token_counter

    def _run(self, messages, response_format=None, tools=None):
        return self.run_response

    async def _arun(self, messages, response_format=None, tools=None):
        return self.run_response


def _make_chat_completion(
    response_id: str,
    message: ChatCompletionMessage,
    finish_reason: Literal[
        "stop",
        "length",
        "tool_calls",
        "content_filter",
        "function_call",
    ],
) -> ChatCompletion:
    """Create a deterministic chat completion for tool-call tests."""
    return ChatCompletion(
        id=response_id,
        choices=[
            Choice(
                finish_reason=finish_reason,
                index=0,
                message=message,
            )
        ],
        created=1730753000,
        model="test-model",
        object="chat.completion",
        usage=CompletionUsage(
            completion_tokens=10,
            prompt_tokens=20,
            total_tokens=30,
        ),
    )


def _make_tool_calls_message(calls, content=None):
    """Build a ``ChatCompletionMessage`` requesting the given tool calls.

    Args:
        calls: An iterable of ``(tool_call_id, tool_name)`` pairs. Each
            call is issued with empty ``{}`` arguments.
        content: Optional assistant text content alongside the tool calls.
    """
    return ChatCompletionMessage(
        content=content,
        role="assistant",
        function_call=None,
        tool_calls=[
            ChatCompletionMessageFunctionToolCall(
                id=call_id,
                function=Function(arguments="{}", name=name),
                type="function",
            )
            for call_id, name in calls
        ],
    )


def _final_text_message(text: str = "Done.") -> ChatCompletionMessage:
    """Build a plain assistant text response with no tool calls."""
    return ChatCompletionMessage(
        content=text,
        role="assistant",
        function_call=None,
        tool_calls=None,
    )


def _batch(*ids):
    return _make_chat_completion(
        f"resp_{ids[0]}",
        _make_tool_calls_message([(call_id, "tool") for call_id in ids]),
        "tool_calls",
    )


def _final():
    return _make_chat_completion("final", _final_text_message(), "stop")


def _agent(responses, *, use_async=False, **kwargs):
    executed = []

    def tool() -> str:
        """Record one invocation."""
        executed.append("called")
        return "ok"

    model = DummyToolModel(ModelType.STUB)
    if use_async:
        run = AsyncMock(side_effect=responses)
        model.arun = run
    else:
        run = MagicMock(side_effect=responses)
        model.run = run

    agent = ChatAgent(
        model=model,
        system_message="You are a helpful assistant.",
        tools=[FunctionTool(tool)],
        **kwargs,
    )
    return agent, run, executed


def _step(agent, use_async):
    if use_async:
        return asyncio.run(agent.astep("Run the tool."))
    return agent.step("Run the tool.")


@pytest.mark.parametrize("use_async", [False, True])
def test_budget_across_batches(use_async):
    """The second batch has only one call left in the budget."""
    agent, run, executed = _agent(
        [_batch("a"), _batch("b", "c", "d"), _final()],
        use_async=use_async,
        max_tool_calls=2,
        max_iteration=None,
    )
    response = _step(agent, use_async)

    assert response.msg.content == "Done."
    assert len(executed) == 2
    assert run.call_count == 3
    assert run.call_args_list[0].args[2]
    assert run.call_args_list[1].args[2]
    assert not run.call_args_list[2].args[2]

    messages, _ = agent.memory.get_context()
    results = [msg for msg in messages if msg.get("role") == "tool"]
    assert [msg["tool_call_id"] for msg in results] == ["a", "b", "c", "d"]
    for msg in results[2:]:
        assert "max_tool_calls" in msg["content"]


@pytest.mark.parametrize("use_async", [False, True])
def test_internal_request_after_tools_withheld(use_async):
    """A backend ignoring the empty tool list must not loop forever."""
    agent, run, executed = _agent(
        [_batch("a"), _batch("b")],
        use_async=use_async,
        max_tool_calls=1,
    )
    response = _step(agent, use_async)

    assert run.call_count == 2
    assert len(executed) == 1
    assert response.terminated
    assert response.info["termination_reasons"] == ["max_tool_calls_exceeded"]
    messages, _ = agent.memory.get_context()
    assert messages[-1]["tool_call_id"] == "b"


def test_budget_resets_between_steps():
    agent, _, executed = _agent(
        [_batch("a"), _final(), _batch("b"), _final()],
        max_tool_calls=1,
    )
    assert agent.step("Run the tool.").msg.content == "Done."
    assert agent.step("Run it again.").msg.content == "Done."
    assert len(executed) == 2


def test_default_does_not_limit_tools():
    agent, run, executed = _agent([_batch("a", "b"), _batch("c"), _final()])
    assert agent.step("Run the tool.").msg.content == "Done."
    assert len(executed) == 3
    assert run.call_args_list[-1].args[2]


def test_iteration_limit_still_applies():
    agent, run, executed = _agent(
        [_batch("a", "b")], max_iteration=1, max_tool_calls=1
    )
    agent.step("Run both tools.")
    assert len(executed) == 1
    assert run.call_count == 1


def test_agent_id_positional_compatibility():
    params = list(inspect.signature(ChatAgent.__init__).parameters)
    assert params[params.index("max_iteration") + 1] == "agent_id"


def test_clone_preserves_max_tool_calls():
    """ChatAgent.clone() preserves the configured max_tool_calls value."""
    model = DummyToolModel(ModelType.STUB)
    agent = ChatAgent(
        system_message="You are a helpful assistant.",
        model=model,
        max_tool_calls=3,
    )

    cloned = agent.clone()

    assert cloned.max_tool_calls == 3
    assert cloned.max_tool_calls == agent.max_tool_calls


@pytest.mark.parametrize("value", [None, 1, 2, 100])
def test_max_tool_calls_accepts_valid_values(value):
    """None and any positive integer are accepted."""
    model = DummyToolModel(ModelType.STUB)
    agent = ChatAgent(model=model, max_tool_calls=value)
    assert agent.max_tool_calls == value


@pytest.mark.parametrize("value", [0, -1, 1.5, "5", True, False])
def test_max_tool_calls_rejects_invalid_values(value):
    """Zero, negative numbers, non-integers, and bools are all rejected
    (bool is a subclass of int in Python, so it must be excluded
    explicitly)."""
    model = DummyToolModel(ModelType.STUB)
    with pytest.raises(ValueError):
        ChatAgent(model=model, max_tool_calls=value)
