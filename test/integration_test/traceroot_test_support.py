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

"""Provider fixtures and fallback checks for the traceroot subprocesses."""

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

import httpx

if TYPE_CHECKING:
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )


def _completion(
    content: str = "", *, tool: str = "", **arguments: object
) -> httpx.Response:
    r"""Simulate only the OpenAI response. CAMEL executes the real tools."""
    if tool:
        message = {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": f"call_{tool}",
                    "type": "function",
                    "function": {
                        "name": tool,
                        "arguments": json.dumps(arguments),
                    },
                }
            ],
        }
        reason = "tool_calls"
    else:
        message = {"role": "assistant", "content": content}
        reason = "stop"

    return httpx.Response(
        200,
        json={
            "id": f"chatcmpl-{reason}",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-5.4-mini",
            "choices": [
                {"index": 0, "message": message, "finish_reason": reason}
            ],
        },
    )


def _stream_response(
    reply: httpx.Response, *, extra_deltas: tuple[dict, ...] = ()
) -> httpx.Response:
    r"""Include a usage chunk so CAMEL stops before the SDK sees [DONE]."""
    data = reply.json()
    (choice,) = data.pop("choices")
    delta = choice["message"]
    for index, call in enumerate(delta.get("tool_calls", [])):
        call["index"] = index
    data["object"] = "chat.completion.chunk"
    chunks = [
        {
            **data,
            "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
        },
        {
            **data,
            "choices": [
                {
                    "index": 0,
                    "delta": {},
                    "finish_reason": choice["finish_reason"],
                }
            ],
        },
        {
            **data,
            "choices": [],
            "usage": {
                "completion_tokens": 2,
                "prompt_tokens": 3,
                "total_tokens": 5,
            },
        },
    ]
    chunks[1:1] = [
        {
            **data,
            "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
        }
        for delta in extra_deltas
    ]
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
    return httpx.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        content=body + "data: [DONE]\n\n",
    )


def _agent(stream: bool, **kwargs):
    from camel.agents import ChatAgent
    from camel.models import OpenAIModel
    from camel.models.stub_model import StubTokenCounter
    from camel.types import ModelType

    return ChatAgent(
        model=OpenAIModel(
            ModelType.GPT_5_4_MINI,
            model_config_dict={"stream": stream},
            token_counter=StubTokenCounter(),
        ),
        **kwargs,
    )


async def _check_fallback_usage(exporter: "InMemorySpanExporter") -> None:
    import traceroot  # type: ignore[import]
    from opentelemetry import trace

    from camel.agents import ChatAgent
    from camel.models.reka_model import RekaModel
    from camel.models.stub_model import StubModel
    from camel.types import ChatCompletion, ModelType

    class LegacyUsage:
        def dict(self) -> dict[str, int]:
            return {
                "prompt_tokens": 2,
                "completion_tokens": 1,
                "total_tokens": 3,
            }

    # Exercise Reka's response conversion without a provider client.
    reka = object.__new__(RekaModel)

    def reply(usage: object) -> ChatCompletion:
        return reka._convert_reka_to_openai_response(
            SimpleNamespace(
                id="chat-reka",
                model="reka-core",
                usage=usage,
                responses=[
                    SimpleNamespace(
                        finish_reason="stop",
                        message=SimpleNamespace(
                            role="assistant", content="Done"
                        ),
                    )
                ],
            )
        )

    traceroot.initialize()
    model = StubModel(ModelType.STUB)
    agent = ChatAgent(model=model)
    with (
        patch.object(model, "_run", return_value=reply(LegacyUsage())),
        patch.object(model, "_arun", return_value=reply(LegacyUsage())),
    ):
        assert agent.step("First").msg.content == "Done"
        assert (await agent.astep("Second")).msg.content == "Done"

    # An unexpected usage object must not suppress the model span.
    with (
        trace.get_tracer(__name__).start_as_current_span("caller"),
        patch.object(model, "_run", return_value=reply(object())),
    ):
        response = model.run([{"role": "user", "content": "Third"}])
        assert isinstance(response, ChatCompletion)
        assert response.choices[0].message.content == "Done"
    traceroot.flush()
    spans = [
        span
        for span in exporter.get_finished_spans()
        if span.attributes.get("traceroot.span.type") == "llm"
    ]
    assert len(spans) == 3
    for span in spans:
        assert span.attributes["traceroot.span.output"] == "Done"
    for span in spans[:2]:
        usage = json.loads(str(span.attributes["traceroot.llm.usage"]))
        assert usage["total_tokens"] == 3
    assert "traceroot.llm.usage" not in spans[-1].attributes


async def _check_fallback_stream_tools(
    exporter: "InMemorySpanExporter", *, reuse_index: bool = False
) -> None:
    import traceroot  # type: ignore[import]

    traceroot.initialize()

    def add(a: int, b: int) -> int:
        """Add two integers."""
        return a + b

    for asynchronous in (False, True):
        reply = _completion(tool="add", a=3, b=4)
        data = reply.json()
        calls = data["choices"][0]["message"]["tool_calls"]
        other = {
            "id": "call_other",
            "type": "function",
            "function": {"name": "add", "arguments": '{"a":5,'},
        }
        extra_deltas: tuple[dict[str, object], ...]
        if reuse_index:
            extra_deltas = (
                {"tool_calls": [{**other, "index": 0}]},
                {
                    "tool_calls": [
                        {"index": 0, "function": {"arguments": '"b":6}'}},
                    ]
                },
            )
        else:
            calls[0]["function"]["arguments"] = '{"a":3,'
            calls.append(other)
            extra_deltas = (
                {
                    "tool_calls": [
                        {"index": 1, "function": {"arguments": '"b":6}'}},
                        {"index": 0, "function": {"arguments": '"b":4}'}},
                    ]
                },
            )
        replies = [
            _stream_response(
                httpx.Response(200, json=data),
                extra_deltas=extra_deltas,
            ),
            _stream_response(_completion("Done")),
        ]
        transport = (
            "httpx.AsyncHTTPTransport.handle_async_request"
            if asynchronous
            else "httpx.HTTPTransport.handle_request"
        )
        agent = _agent(True, tools=[add], stream_accumulate=True)
        with patch(transport, side_effect=replies) as requests:
            final = (
                await (await agent.astep("Add"))
                if asynchronous
                else agent.step("Add")
            )
            assert final.msg.content == "Done"
            assert sorted(
                tool.result for tool in final.info["tool_calls"]
            ) == [7, 11]
            assert requests.call_count == 2
        traceroot.flush()
        models = [
            span
            for span in exporter.get_finished_spans()
            if span.attributes.get("traceroot.span.type") == "llm"
        ]
        first, last = sorted(models, key=lambda span: span.start_time or 0)
        calls = json.loads(str(first.attributes["traceroot.span.output"]))[
            "tool_calls"
        ]
        assert [
            (
                call["id"],
                call["function"]["name"],
                json.loads(call["function"]["arguments"]),
            )
            for call in calls
        ] == [
            ("call_add", "add", {"a": 3, "b": 4}),
            ("call_other", "add", {"a": 5, "b": 6}),
        ]
        assert last.attributes["traceroot.span.output"] == "Done"
        exporter.clear()


async def _check_nested_sessions(exporter: "InMemorySpanExporter") -> None:
    import traceroot  # type: ignore[import]
    from opentelemetry import trace

    traceroot.initialize()
    inner = _agent(False, agent_id="inner")

    def ask_inner() -> str:
        """Delegate to the inner agent."""
        return inner.step("Child").msg.content

    for asynchronous in (False, True):
        for stream in (False, True):
            outer = _agent(
                stream,
                agent_id="outer",
                tools=[ask_inner],
                stream_accumulate=True,
            )
            outer_replies = [
                _completion(tool="ask_inner"),
                _completion("Done"),
            ]
            if stream:
                outer_replies = [
                    _stream_response(reply) for reply in outer_replies
                ]
            sync_replies = (
                [_completion("Inner")]
                if asynchronous
                else [
                    outer_replies[0],
                    _completion("Inner"),
                    outer_replies[1],
                ]
            )
            with (
                trace.get_tracer(__name__).start_as_current_span("caller"),
                patch(
                    "httpx.HTTPTransport.handle_request",
                    side_effect=sync_replies,
                ),
                patch(
                    "httpx.AsyncHTTPTransport.handle_async_request",
                    side_effect=outer_replies,
                ),
            ):
                traceroot.update_current_trace(session_id="caller")
                final = (
                    await outer.astep("Parent")
                    if asynchronous
                    else outer.step("Parent")
                )
                if asynchronous and stream:
                    final = await final
                assert final.msg.content == "Done"
                assert final.info["tool_calls"][0].result == "Inner"

            # The inherited context must end with the outer step.
            with patch(
                "httpx.HTTPTransport.handle_request",
                return_value=_completion("Done"),
            ):
                assert inner.step("Independent").msg.content == "Done"
            traceroot.flush()
            agents = [
                span
                for span in exporter.get_finished_spans()
                if span.attributes.get("traceroot.span.type") == "agent"
            ]
            assert [
                span.attributes["traceroot.trace.session_id"]
                for span in agents
            ] == [
                "caller",
                "caller",
                "inner",
            ]
            child, parent, _ = agents
            assert child.context.trace_id == parent.context.trace_id
            (tool_span,) = [
                span
                for span in exporter.get_finished_spans()
                if span.name == "ask_inner"
            ]
            assert (
                child.parent
                and child.parent.span_id == tool_span.context.span_id
            )
            assert (
                tool_span.parent
                and tool_span.parent.span_id == parent.context.span_id
            )
            exporter.clear()
