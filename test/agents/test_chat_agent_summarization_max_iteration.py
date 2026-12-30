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
import json
from types import SimpleNamespace

import pytest

from camel.agents import ChatAgent
from camel.messages import BaseMessage
from camel.models import ModelFactory
from camel.toolkits import FunctionTool
from camel.types import ChatCompletion, ModelPlatformType, ModelType
from camel.types.enums import OpenAIBackendRole


def _act(i: str) -> str:
    """Do something.

    Args:
        i (str): An id.
    """
    return "done"


def _make_completion(request_kind: str, call_index: int) -> ChatCompletion:
    calls = (
        [
            dict(
                id=f"c{call_index}",
                type="function",
                function=dict(name="_act", arguments=json.dumps({"i": "1"})),
            )
        ]
        if request_kind == "step"
        else None
    )
    return ChatCompletion.model_validate(
        dict(
            id="x",
            model="stub",
            object="chat.completion",
            created=0,
            usage=dict(
                prompt_tokens=12000,
                completion_tokens=1,
                total_tokens=12001,
            ),
            choices=[
                dict(
                    index=0,
                    logprobs=None,
                    finish_reason="tool_calls"
                    if request_kind == "step"
                    else "stop",
                    message=dict(
                        role="assistant",
                        content="" if request_kind == "step" else "a summary",
                        tool_calls=calls,
                    ),
                )
            ],
        )
    )


def _make_stream_tool_call_chunks(call_index: int):
    yield SimpleNamespace(
        id="s",
        choices=[
            SimpleNamespace(
                index=0,
                delta=SimpleNamespace(
                    content=None,
                    reasoning_content=None,
                    tool_calls=[
                        SimpleNamespace(
                            index=0,
                            id=f"c{call_index}",
                            function=SimpleNamespace(
                                name="_act",
                                arguments=json.dumps({"i": "1"}),
                            ),
                        )
                    ],
                ),
                finish_reason="tool_calls",
            )
        ],
        usage=None,
    )


def _prefill_long_history(agent: ChatAgent, monkeypatch) -> None:
    monkeypatch.setattr(
        agent.model_backend.token_counter,
        "count_tokens_from_messages",
        lambda messages: 1200,
    )
    agent.update_memory(
        BaseMessage.make_user_message(
            role_name="User",
            content="previous conversation context",
        ),
        OpenAIBackendRole.USER,
    )


@pytest.mark.parametrize(
    ("limit", "expected_requests"),
    [
        (1, ["step"]),
        (2, ["step", "step"]),
        (3, ["step", "summary", "step"]),
        (6, ["step", "summary", "step", "summary", "step", "step"]),
    ],
)
def test_sync_step_counts_summarization_in_max_iteration(
    tmp_path, monkeypatch, limit, expected_requests
):
    monkeypatch.chdir(tmp_path)
    requests = []

    def run(messages, response_format=None, tools=None):
        kind = "step" if tools else "summary"
        requests.append(kind)
        return _make_completion(kind, len(requests))

    model = ModelFactory.create(ModelPlatformType.DEFAULT, ModelType.STUB)
    model.run = run
    agent = ChatAgent(
        "You are helpful.",
        model=model,
        tools=[FunctionTool(_act)],
        max_iteration=limit,
        token_limit=20000,
    )

    agent.step("hi")

    assert requests == expected_requests
    assert len(requests) <= limit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "expected_requests"),
    [
        (1, ["step"]),
        (2, ["step", "step"]),
        (3, ["step", "summary", "step"]),
        (6, ["step", "summary", "step", "summary", "step", "step"]),
    ],
)
async def test_async_step_counts_summarization_in_max_iteration(
    tmp_path, monkeypatch, limit, expected_requests
):
    monkeypatch.chdir(tmp_path)
    requests = []

    async def arun(messages, response_format=None, tools=None):
        kind = "step" if tools else "summary"
        requests.append(kind)
        return _make_completion(kind, len(requests))

    model = ModelFactory.create(ModelPlatformType.DEFAULT, ModelType.STUB)
    model.arun = arun
    agent = ChatAgent(
        "You are helpful.",
        model=model,
        tools=[FunctionTool(_act)],
        max_iteration=limit,
        token_limit=20000,
    )

    await agent.astep("hi")

    assert requests == expected_requests
    assert len(requests) <= limit


@pytest.mark.parametrize(
    ("limit", "expected_requests"),
    [
        (1, ["step"]),
        (2, ["summary", "step"]),
        (3, ["summary", "step", "step"]),
    ],
)
def test_sync_stream_counts_summarization_in_max_iteration(
    tmp_path, monkeypatch, limit, expected_requests
):
    monkeypatch.chdir(tmp_path)
    requests = []

    def run(messages, response_format=None, tools=None):
        kind = "step" if tools else "summary"
        requests.append(kind)
        if kind == "summary":
            return _make_completion(kind, len(requests))
        return _make_stream_tool_call_chunks(len(requests))

    model = ModelFactory.create(
        ModelPlatformType.DEFAULT,
        ModelType.STUB,
        model_config_dict={"stream": True},
    )
    model.run = run
    agent = ChatAgent(
        "You are helpful.",
        model=model,
        tools=[FunctionTool(_act)],
        max_iteration=limit,
        token_limit=2000,
        stream_accumulate=False,
    )
    _prefill_long_history(agent, monkeypatch)

    list(agent.step("hi"))

    assert requests == expected_requests
    assert len(requests) <= limit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "expected_requests"),
    [
        (1, ["step"]),
        (2, ["summary", "step"]),
        (3, ["summary", "step", "step"]),
    ],
)
async def test_async_stream_counts_summarization_in_max_iteration(
    tmp_path, monkeypatch, limit, expected_requests
):
    monkeypatch.chdir(tmp_path)
    requests = []

    async def arun(messages, response_format=None, tools=None):
        kind = "step" if tools else "summary"
        requests.append(kind)
        if kind == "summary":
            return _make_completion(kind, len(requests))

        async def _agen():
            for chunk in _make_stream_tool_call_chunks(len(requests)):
                yield chunk

        return _agen()

    model = ModelFactory.create(
        ModelPlatformType.DEFAULT,
        ModelType.STUB,
        model_config_dict={"stream": True},
    )
    model.arun = arun
    agent = ChatAgent(
        "You are helpful.",
        model=model,
        tools=[FunctionTool(_act)],
        max_iteration=limit,
        token_limit=2000,
        stream_accumulate=False,
    )
    _prefill_long_history(agent, monkeypatch)

    response = await agent.astep("hi")
    async for _ in response:
        pass

    assert requests == expected_requests
    assert len(requests) <= limit


def test_full_compression_branch_skips_when_one_call_left(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    requests = []

    def run(messages, response_format=None, tools=None):
        kind = "step" if tools else "summary"
        requests.append(kind)
        return _make_completion(kind, len(requests))

    model = ModelFactory.create(ModelPlatformType.DEFAULT, ModelType.STUB)
    model.run = run
    agent = ChatAgent(
        "You are helpful.",
        model=model,
        tools=[FunctionTool(_act)],
        max_iteration=1,
        token_limit=20000,
    )
    agent._summary_token_count = 19000

    agent.step("hi")

    assert requests == ["step"]
