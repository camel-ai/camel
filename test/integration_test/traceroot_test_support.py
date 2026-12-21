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
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import httpx
import pytest

if TYPE_CHECKING:
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # type: ignore[import]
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


def _model(stream: bool):
    from camel.models import OpenAIModel
    from camel.models.stub_model import StubTokenCounter
    from camel.types import ModelType

    return OpenAIModel(
        ModelType.GPT_5_4_MINI,
        model_config_dict={"stream": stream},
        token_counter=StubTokenCounter(),
    )


def _agent(stream: bool, **kwargs):
    from camel.agents import ChatAgent

    return ChatAgent(model=_model(stream), **kwargs)


async def _check_direct_model(
    exporter: "InMemorySpanExporter", *, native: bool = False
) -> None:
    import traceroot  # type: ignore[import]
    from openai.lib.streaming.chat import (
        AsyncChatCompletionStreamManager,
        ChatCompletionStreamManager,
    )
    from opentelemetry import trace  # type: ignore[import]
    from pydantic import BaseModel

    from camel.utils import get_traceroot_status, is_traceroot_available

    class Answer(BaseModel):
        value: str

    if native:
        traceroot.initialize(integrations=[traceroot.Integration.OPENAI])

    # The fallback path must also work with only the environment configured.
    for asynchronous in (False, True):
        transport = (
            "httpx.AsyncHTTPTransport.handle_async_request"
            if asynchronous
            else "httpx.HTTPTransport.handle_request"
        )
        for stream, structured in (
            (False, False),
            (False, True),
            (True, False),
            (True, True),
        ):
            model = _model(stream)
            answer = '{"value":"ok"}' if structured else "Done"
            reply = _completion(answer)
            messages = [{"role": "user", "content": "Answer"}]
            response_format = Answer if structured else None
            exporter.clear()
            with patch(
                transport,
                return_value=_stream_response(reply) if stream else reply,
            ):
                with traceroot.using_attributes(
                    session_id="direct",
                    user_id="caller",
                    metadata={"feature": "model"},
                    tags=["standalone"],
                ):
                    result = (
                        await model.arun(messages, response_format)
                        if asynchronous
                        else model.run(messages, response_format)
                    )
                if stream:
                    # A lazy stream belongs to the original caller, even
                    # when advanced under another trace and context.
                    with (
                        traceroot.using_attributes(session_id="unrelated"),
                        trace.get_tracer(__name__).start_as_current_span(
                            "unrelated"
                        ),
                    ):
                        if structured:
                            if asynchronous:
                                assert isinstance(
                                    result, AsyncChatCompletionStreamManager
                                )
                                async with result as parsed:
                                    final = await parsed.get_final_completion()
                            else:
                                assert isinstance(
                                    result, ChatCompletionStreamManager
                                )
                                with result as sync_parsed:
                                    final = sync_parsed.get_final_completion()
                            assert final.choices[0].message.content == answer
                        else:
                            chunks = (
                                [chunk async for chunk in result]
                                if asynchronous
                                else list(result)
                            )
                            assert (
                                "".join(
                                    choice.delta.content or ""
                                    for chunk in chunks
                                    for choice in chunk.choices
                                )
                                == answer
                            )
                else:
                    assert result.choices[0].message.content == answer

            traceroot.flush()
            assert is_traceroot_available()
            assert get_traceroot_status()["reason"] == "ready"
            (span,) = [
                item
                for item in exporter.get_finished_spans()
                if item.name != "unrelated"
            ]
            assert span.parent is None
            attributes = span.attributes
            assert attributes is not None
            assert attributes["session.id"] == "direct"
            assert attributes["user.id"] == "caller"
            assert json.loads(str(attributes["metadata"])) == {
                "feature": "model"
            }
            assert attributes["tag.tags"] == ("standalone",)
            if native:
                assert attributes["openinference.span.kind"] == "LLM"
                assert "Answer" in str(attributes["input.value"])
                assert ("ok" if structured else "Done") in str(
                    attributes["output.value"]
                )
            else:
                assert attributes["traceroot.span.type"] == "llm"
                assert "Answer" in str(attributes["traceroot.span.input"])
                assert attributes["traceroot.span.output"] == answer
                if stream:
                    usage = json.loads(str(attributes["traceroot.llm.usage"]))
                    assert usage["total_tokens"] == 5

    if not native:
        exporter.clear()
        model = _model(False)
        with patch.object(model, "_run", side_effect=RuntimeError("failed")):
            with pytest.raises(RuntimeError, match="failed"):
                model.run([{"role": "user", "content": "Error"}])
        traceroot.flush()
        (span,) = exporter.get_finished_spans()
        assert span.status.status_code == trace.StatusCode.ERROR


async def _check_direct_close(exporter: "InMemorySpanExporter") -> None:
    import traceroot  # type: ignore[import]
    from opentelemetry import context, trace  # type: ignore[import]
    from pydantic import BaseModel

    from camel.types import ChatCompletionChunk

    class Answer(BaseModel):
        value: str

    traceroot.initialize()
    for asynchronous in (False, True):
        transport = (
            "httpx.AsyncHTTPTransport.handle_async_request"
            if asynchronous
            else "httpx.HTTPTransport.handle_request"
        )
        for structured in (False, True):
            response_format = Answer if structured else None
            first = '{"value":"A' if structured else "A"
            tail = 'B"}' if structured else "B"
            model = _model(True)
            modes = (
                ("empty", "partial", "error")
                if structured
                else ("empty", "partial")
            )
            for mode in modes:
                exporter.clear()
                reply = _stream_response(
                    _completion(first), extra_deltas=({"content": tail},)
                )
                messages = [{"role": "user", "content": "Answer"}]
                with (
                    patch(transport, return_value=reply),
                    pytest.raises(RuntimeError, match="failed")
                    if mode == "error"
                    else nullcontext(),
                ):
                    if asynchronous:
                        manager = await model.arun(messages, response_format)
                        async with manager as stream:
                            if mode == "partial":
                                await anext(stream)
                            elif mode == "error":
                                raise RuntimeError("failed")
                    else:
                        manager = model.run(messages, response_format)
                        with manager as stream:
                            if mode == "partial":
                                next(stream)
                            elif mode == "error":
                                raise RuntimeError("failed")

                traceroot.flush()
                (span,) = exporter.get_finished_spans()
                assert span.parent is None
                assert span.attributes is not None
                assert span.attributes["traceroot.span.type"] == "llm"
                # Closing early must not consume the rest of the response.
                assert span.attributes.get("traceroot.span.output", "") == (
                    first if mode == "partial" else ""
                )
                assert (span.status.status_code == trace.StatusCode.ERROR) == (
                    mode == "error"
                )
                assert not trace.get_current_span().is_recording()

    @contextmanager
    def native_span(early: bool):
        # Some native integrations identify LLM spans only when they end.
        span = trace.get_tracer(__name__).start_span(
            "native",
            attributes={"openinference.span.kind": "LLM"} if early else {},
        )
        try:
            yield
        finally:
            span.set_attribute("openinference.span.kind", "LLM")
            span.set_attribute(
                "session.id", str(context.get_value("session.id"))
            )
            span.end()

    chunk = ChatCompletionChunk(
        id="native",
        object="chat.completion.chunk",
        created=1,
        model="test",
        choices=[],
    )

    def chunks(early: bool):
        with native_span(early):
            yield chunk

    async def achunks(early: bool):
        with native_span(early):
            yield chunk

    for early in (False, True):
        for asynchronous in (False, True):
            exporter.clear()
            model = _model(True)
            with traceroot.using_attributes(session_id="direct"):
                if asynchronous:
                    with patch.object(
                        model, "_arun", return_value=achunks(early)
                    ):
                        result = await model.arun([])
                else:
                    with patch.object(
                        model, "_run", return_value=chunks(early)
                    ):
                        result = model.run([])
            with traceroot.using_attributes(session_id="unrelated"):
                if asynchronous:
                    await anext(result)
                    await result.aclose()
                else:
                    next(result)
                    result.close()
            traceroot.flush()
            (span,) = exporter.get_finished_spans()
            assert span.name == "native"
            assert span.attributes is not None
            assert span.attributes["session.id"] == "direct"


async def _check_trace_contexts(exporter: "InMemorySpanExporter") -> None:
    import traceroot  # type: ignore[import]
    from opentelemetry import trace  # type: ignore[import]

    traceroot.initialize()
    for asynchronous in (False, True):
        transport = (
            "httpx.AsyncHTTPTransport.handle_async_request"
            if asynchronous
            else "httpx.HTTPTransport.handle_request"
        )
        for stream in (False, True):
            exporter.clear()
            agent = _agent(stream, stream_accumulate=True)
            reply = _completion("Done")
            with patch(
                transport,
                return_value=_stream_response(reply) if stream else reply,
            ):
                with traceroot.using_attributes(
                    session_id="caller-session",
                    user_id="caller-user",
                    metadata={"feature": "agent"},
                    tags=["caller-tag"],
                ):
                    response = (
                        await agent.astep("Answer")
                        if asynchronous
                        else agent.step("Answer")
                    )
                if stream:
                    with (
                        traceroot.using_attributes(session_id="unrelated"),
                        trace.get_tracer(__name__).start_as_current_span(
                            "unrelated"
                        ),
                    ):
                        response = (
                            await response
                            if asynchronous
                            else list(response)[-1]
                        )
                assert response.msg.content == "Done"

            traceroot.flush()
            model, root = [
                span
                for span in exporter.get_finished_spans()
                if span.name != "unrelated"
            ]
            assert root.parent is None
            assert (
                model.parent and model.parent.span_id == root.context.span_id
            )
            assert root.attributes is not None
            assert (
                root.attributes["traceroot.trace.session_id"]
                == "caller-session"
            )
            agent_metadata = json.loads(
                str(root.attributes["traceroot.span.metadata"])
            )
            assert agent_metadata["metadata"] == {"feature": "agent"}
            assert agent_metadata["tag.tags"] == ["caller-tag"]
            for span in (root, model):
                assert span.attributes is not None
                assert span.attributes["session.id"] == "caller-session"
                assert span.attributes["user.id"] == "caller-user"
                assert json.loads(str(span.attributes["metadata"])) == {
                    "feature": "agent"
                }
                assert span.attributes["tag.tags"] == ("caller-tag",)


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
            Mock(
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
        if (span.attributes or {}).get("traceroot.span.type") == "llm"
    ]
    assert len(spans) == 3
    for span in spans:
        assert span.attributes is not None
        assert span.attributes["traceroot.span.output"] == "Done"
    for span in spans[:2]:
        assert span.attributes is not None
        usage = json.loads(str(span.attributes["traceroot.llm.usage"]))
        assert usage["total_tokens"] == 3
    assert spans[-1].attributes is not None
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
            if (span.attributes or {}).get("traceroot.span.type") == "llm"
        ]
        first, last = sorted(models, key=lambda span: span.start_time or 0)
        assert first.attributes is not None
        assert last.attributes is not None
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
                if (span.attributes or {}).get("traceroot.span.type")
                == "agent"
            ]
            assert [
                (span.attributes or {})["traceroot.trace.session_id"]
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
