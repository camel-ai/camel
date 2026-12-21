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

import asyncio
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

import httpx
import pytest

from .traceroot_test_support import (
    _agent,
    _check_direct_close,
    _check_direct_model,
    _check_fallback_stream_tools,
    _check_fallback_usage,
    _check_nested_sessions,
    _check_trace_contexts,
    _completion,
    _model,
    _stream_response,
)


@pytest.mark.parametrize(
    "case",
    [
        "compat",
        "model_disabled",
        "missing_sdk",
        "langfuse_precedence",
        "missing_key",
        "configuration",
        "configuration_factory",
        "configuration_disabled",
        "stream_preview_sync",
        "stream_preview_async",
        "stream_close_async",
        "sum",
        "tools",
        "outcomes",
        "paths",
        "close",
        "fallback_usage",
        "fallback_stream_tools",
        "fallback_reused_tool_index",
        "direct_model",
        "direct_model_native",
        "direct_model_close",
        "trace_contexts",
        "nested_sessions",
        "sessions",
        "providers",
    ],
)
def test_traceroot(case: str) -> None:
    r"""Isolate import-time flags and OpenTelemetry's global provider."""
    tracing_disabled = case.startswith("stream_") or case == "model_disabled"
    if (
        case not in ("compat", "missing_sdk", "langfuse_precedence")
        and not tracing_disabled
    ):
        pytest.importorskip("traceroot", minversion="0.5.2")
    if case == "providers":
        for package in ("cohere", "anthropic", "boto3"):
            pytest.importorskip(package)
    root = Path(__file__).resolve().parents[2]
    subprocess.run(
        [sys.executable, "-m", "integration_test.test_traceroot", case],
        cwd=root,
        env={
            **os.environ,
            "PYTHONPATH": str(root / "test"),
            "PYTHON_DOTENV_DISABLED": "1",
            "TRACEROOT_ENABLED": "false" if tracing_disabled else "true",
            "LANGFUSE_ENABLED": "true"
            if case == "langfuse_precedence"
            else "false",
            "TRACEROOT_API_KEY": "" if case == "missing_key" else "test",
            "TRACEROOT_HOST_URL": "https://traceroot.invalid",
            "OPENAI_API_KEY": "test",
            "OPENAI_API_BASE_URL": "https://openai.invalid/v1",
        },
        check=True,
        timeout=60,
    )


def _check_preview_sync() -> None:
    reply = _stream_response(
        _completion("DO"), extra_deltas=({"content": "NE"},)
    )
    with patch("httpx.HTTPTransport.handle_request", return_value=reply):
        response = _agent(True, stream_accumulate=True).step("Answer")
        for preview in response:
            assert preview.msg.content == "DO"
            break
        assert response.msg.content == "DONE"
        assert response.info["partial"] is False
        response.close()
        response.close()


async def _check_preview_async() -> None:
    reply = _stream_response(
        _completion("DO"), extra_deltas=({"content": "NE"},)
    )
    with patch(
        "httpx.AsyncHTTPTransport.handle_async_request", return_value=reply
    ):
        response = await _agent(True, stream_accumulate=True).astep("Answer")
        async for preview in response:
            assert preview.msg.content == "DO"
            break
        # Allow Python to finalize the temporary iterator.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        final = await response
        assert final.msg.content == "DONE"
        assert final.info["partial"] is False
        await response.aclose()
        await response.aclose()


async def _check_async_stream_close() -> None:
    from openai import AsyncStream

    from camel.utils.stream_utils import close_async_stream

    class StreamProxy(AsyncStream):
        """Model a wrapper whose aclose delegates to the SDK stream."""

        def __init__(self, stream):
            self.stream = stream

        async def __anext__(self):
            return await anext(self.stream)

        async def close(self):
            await self.stream.close()

        async def aclose(self):
            await self.stream.aclose()

    def add() -> int:
        """Return the sum of three and four."""
        return 7

    agent = _agent(True, tools=[add], stream_accumulate=True)
    client = agent.model_backend.current_model._async_client
    create = client.chat.completions.create
    proxies = []

    async def wrap(*args, **kwargs):
        proxy = StreamProxy(await create(*args, **kwargs))
        proxies.append(proxy)
        return proxy

    with (
        patch.object(client.chat.completions, "create", side_effect=wrap),
        patch(
            "httpx.AsyncHTTPTransport.handle_async_request",
            side_effect=[
                _stream_response(_completion(tool="add")),
                _stream_response(_completion("7")),
            ],
        ) as http,
    ):
        response = await agent.astep("Add")
        final = await response
        assert final.msg.content == "7"
        assert final.info["tool_calls"][0].result == 7
        assert http.call_count == len(proxies) == 2
        assert all(proxy.stream.response.is_closed for proxy in proxies)

    closed = asyncio.Event()

    async def generator():
        try:
            yield "preview"
        finally:
            closed.set()

    stream = generator()
    assert await anext(stream) == "preview"
    await close_async_stream(stream)
    assert closed.is_set()


def _run_example(answer: str) -> None:
    from camel.models.stub_model import StubTokenCounter

    replies = [
        _completion(tool="math_add", a=222991, b=1111),
        _completion(answer),
    ]
    with (
        patch("httpx.HTTPTransport.handle_request", side_effect=replies),
        patch(
            "camel.models.openai_model.OpenAITokenCounter",
            return_value=StubTokenCounter(),
        ),
    ):
        runpy.run_path(
            "examples/debug/traceroot_example.py", run_name="__main__"
        )


def _check_compat() -> None:
    r"""Exercise the current SDK surface even on Python 3.10."""
    sdk = Mock(
        spec=[
            "Integration",
            "initialize",
            "get_client",
            "observe",
            "update_current_span",
            "update_current_trace",
            "flush",
        ]
    )
    sdk.observe.return_value = lambda func: func
    sdk.get_client.return_value.enabled = True
    sys.modules["traceroot"] = sdk

    _run_example("224102")
    sdk.initialize.assert_called_once_with(
        integrations=[sdk.Integration.OPENAI]
    )
    kinds = {call.kwargs.get("type") for call in sdk.observe.call_args_list}
    assert {"agent", "tool"} <= kinds
    sdk.update_current_span.assert_any_call(
        name="math_add", input={"a": 222991, "b": 1111}
    )
    sdk.update_current_span.assert_any_call(output=224102)
    sdk.update_current_span.assert_any_call(output="224102")
    sdk.flush.assert_called_once()

    with pytest.raises(RuntimeError, match="answer"):
        _run_example("999")
    assert sdk.flush.call_count == 2


def _check_inactive_model(scenario: str) -> None:
    r"""Tracing is optional, and enabling Langfuse takes precedence."""
    if scenario == "missing_sdk":
        sys.modules["traceroot"] = None  # type: ignore[assignment]
    elif scenario == "langfuse_precedence":
        langfuse_observe = Mock(side_effect=lambda **kwargs: lambda func: func)
        sys.modules["langfuse"] = ModuleType("langfuse")
        sys.modules["langfuse.decorators"] = Mock(
            observe=langfuse_observe, langfuse_context=Mock()
        )

    from camel.utils import (
        configure_traceroot,
        get_traceroot_status,
        is_traceroot_available,
    )
    from camel.utils import (
        traceroot as integration,
    )

    assert not is_traceroot_available()
    if scenario == "missing_sdk":
        assert get_traceroot_status()["reason"] == "sdk_unavailable"
        with pytest.raises(ImportError, match="traceroot"):
            configure_traceroot(enabled=True)
    elif scenario == "langfuse_precedence":
        configure_traceroot(enabled=True)
        assert get_traceroot_status()["reason"] == "langfuse_enabled"
    elif scenario == "model_disabled":
        configure_traceroot()
        configure_traceroot(enabled=False)
        assert get_traceroot_status()["reason"] == "disabled"
        with pytest.raises(RuntimeError, match="before importing CAMEL"):
            configure_traceroot(enabled=True)

    from camel.models import ModelFactory
    from camel.types import ModelPlatformType, ModelType

    ModelFactory.create(ModelPlatformType.DEFAULT, ModelType.STUB)

    with patch(
        "httpx.HTTPTransport.handle_request", return_value=_completion("Done")
    ):
        result = _model(False).run([{"role": "user", "content": "Answer"}])
    assert result.choices[0].message.content == "Done"
    if scenario == "missing_key":
        assert not integration.sdk.get_client().enabled
        assert not is_traceroot_available()
        assert get_traceroot_status()["reason"] == "missing_api_key"
        integration.sdk.flush()
    else:
        assert integration.update_span is None
        assert sys.modules.get("traceroot") is None
    if scenario == "langfuse_precedence":
        assert langfuse_observe.called


def _check_configuration(
    exporter: "InMemorySpanExporter", scenario: str
) -> None:
    import traceroot  # type: ignore[import]

    from camel.agents import ChatAgent
    from camel.models import ModelFactory
    from camel.models.stub_model import StubTokenCounter
    from camel.types import ModelPlatformType, ModelType
    from camel.utils import (
        configure_traceroot,
        get_traceroot_status,
        is_traceroot_available,
    )

    with patch.object(
        traceroot, "get_client", wraps=traceroot.get_client
    ) as get_client:
        status = get_traceroot_status()
        assert status["sdk_installed"]
        assert status["env_enabled"] is True
        assert status["has_api_key"]
        assert status["reason"] == "not_initialized"
        assert not is_traceroot_available()
        get_client.assert_not_called()

    if scenario == "configuration":
        configure_traceroot(
            api_key="configured-key",
            host_url="https://configured.invalid",
            enabled=True,
            integrations=["openai"],
        )
        assert is_traceroot_available()
        assert get_traceroot_status()["host_url"] == (
            "https://configured.invalid"
        )
        assert traceroot.get_client().api_key == "configured-key"
    elif scenario == "configuration_disabled":
        configure_traceroot(enabled=False)
    else:
        # An optional tracing failure must not prevent creating a model.
        with patch.object(
            traceroot, "get_client", side_effect=RuntimeError("unavailable")
        ):
            ModelFactory.create(ModelPlatformType.DEFAULT, ModelType.STUB)
        assert not is_traceroot_available()

        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        start = Barrier(2)

        def create_stub():
            start.wait(timeout=5)
            return ModelFactory.create(
                ModelPlatformType.DEFAULT, ModelType.STUB
            )

        with (
            patch.object(
                traceroot, "TracerootClient", wraps=traceroot.TracerootClient
            ) as constructor,
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            futures = [executor.submit(create_stub) for _ in range(2)]
            for future in futures:
                future.result(timeout=10)
        constructor.assert_called_once()

    model = ModelFactory.create(
        ModelPlatformType.OPENAI,
        ModelType.GPT_5_4_MINI,
        token_counter=StubTokenCounter(),
    )
    status = get_traceroot_status()
    enabled = scenario != "configuration_disabled"
    assert status["configured"] is enabled
    assert status["enabled"] is enabled
    assert is_traceroot_available() is enabled
    assert status["reason"] == ("ready" if enabled else "disabled")
    assert "configured-key" not in str(status)
    assert status["has_api_key"]
    if scenario == "configuration":
        assert status["host_url"] == "https://configured.invalid"
    else:
        assert status["host_url"] == "https://traceroot.invalid"

    with (
        patch(
            "httpx.HTTPTransport.handle_request",
            return_value=_completion("Done"),
        ),
        traceroot.using_attributes(session_id="configured-session"),
    ):
        if enabled:
            assert get_traceroot_status()["current_session_id"] == (
                "configured-session"
            )
        assert ChatAgent(model=model).step("Answer").msg.content == "Done"

    traceroot.flush()
    spans = exporter.get_finished_spans()
    if enabled:
        assert len(spans) == 2
        (root,) = [span for span in spans if span.parent is None]
        assert root.attributes is not None
        assert root.attributes["traceroot.span.type"] == "agent"
        (llm,) = [span for span in spans if span.parent is not None]
        assert llm.parent and llm.parent.span_id == root.context.span_id
        assert llm.attributes is not None
        if scenario == "configuration":
            assert llm.attributes["openinference.span.kind"] == "LLM"
        else:
            assert llm.attributes["traceroot.span.type"] == "llm"
    else:
        assert not spans


def _check_example(exporter: "InMemorySpanExporter") -> None:
    _run_example("224102")
    root, first, tool, last = sorted(
        exporter.get_finished_spans(), key=lambda span: span.start_time or 0
    )
    assert root.parent is None
    for span in (first, tool, last):
        assert span.context.trace_id == root.context.trace_id
        assert span.parent and span.parent.span_id == root.context.span_id

    assert root.name == "ChatAgent.step"
    assert root.attributes is not None
    assert root.attributes["traceroot.span.type"] == "agent"
    assert "222991" in str(root.attributes["traceroot.span.input"])
    assert root.attributes["traceroot.span.output"] == "224102"
    assert tool.name == "math_add"
    assert tool.attributes is not None
    assert tool.attributes["traceroot.span.type"] == "tool"
    assert json.loads(str(tool.attributes["traceroot.span.input"])) == {
        "a": 222991,
        "b": 1111,
    }
    assert tool.attributes["traceroot.span.output"] == 224102
    assert first.attributes is not None
    assert last.attributes is not None
    assert "math_add" in str(first.attributes["input.value"])
    messages = json.loads(str(last.attributes["input.value"]))["messages"]
    assert messages[-1]["role"] == "tool"
    assert messages[-1]["content"] == "224102"

    for model in (first, last):
        assert model.name == "ChatCompletion"
        assert model.attributes is not None
        assert model.attributes["openinference.span.kind"] == "LLM"
        assert model.attributes["input.value"]
        assert model.attributes["output.value"]


def _check_tools(exporter: "InMemorySpanExporter") -> None:
    import traceroot  # type: ignore[import]
    from opentelemetry import trace  # type: ignore[import]
    from pydantic import BaseModel, SecretStr

    from camel.agents import ChatAgent
    from camel.models.stub_model import StubTokenCounter
    from camel.types import ModelPlatformType, ModelType

    traceroot.initialize(integrations=[traceroot.Integration.OPENAI])

    class Receipt(BaseModel):
        label: str
        secret: SecretStr

    def get_receipt(nested: bool) -> object:
        r"""Return a sample receipt, optionally nested."""
        receipt = Receipt(label="public", secret=SecretStr("private-key"))
        return {"items": [receipt]} if nested else receipt

    def fail_receipt() -> None:
        r"""Simulate a tool whose exception contains sensitive details."""
        raise RuntimeError("private-key")

    # Exercise both tool failure branches and recovery in a timed step.
    for request, masked, output in [
        (_completion(tool="get_receipt", nested=False), False, "public"),
        (_completion(tool="get_receipt", nested=True), False, "public"),
        (_completion(tool="get_receipt", nested=False), True, "masked"),
        (_completion(tool="get_receipt"), False, "Tool execution failed"),
        (_completion(tool="missing"), False, "Tool execution failed"),
        (_completion(tool="fail_receipt"), True, "Tool execution failed"),
        (_completion(tool="missing"), True, "Tool execution failed"),
    ]:
        exporter.clear()
        with (
            patch(
                "httpx.HTTPTransport.handle_request",
                side_effect=[request, _completion("Done")],
            ) as transport,
            patch("camel.agents.chat_agent.logger.warning") as warning,
            patch(
                "camel.models.openai_model.OpenAITokenCounter",
                return_value=StubTokenCounter(),
            ),
            trace.get_tracer(__name__).start_as_current_span("caller"),
        ):
            worker = ChatAgent(
                model=(ModelPlatformType.OPENAI, ModelType.GPT_5_4_MINI),
                tools=[get_receipt, fail_receipt],
                mask_tool_output=masked,
                step_timeout=5,
            )
            response = worker.step("Check receipt")
            assert response.msgs[0].content == "Done"
        traceroot.flush()
        spans = exporter.get_finished_spans()
        _, tool, _, child, parent = spans
        assert child.name == "ChatAgent.step"
        assert child.parent and child.parent.span_id == parent.context.span_id
        assert tool.parent and tool.parent.span_id == child.context.span_id
        assert child.status.status_code != trace.StatusCode.ERROR
        assert tool.attributes is not None
        assert output in str(tool.attributes["traceroot.span.output"])
        assert all("private-key" not in str(s.attributes) for s in spans)
        assert (tool.status.status_code == trace.StatusCode.ERROR) == (
            output == "Tool execution failed"
        )
        if output == "Tool execution failed":
            result = response.info["tool_calls"][0].result
            payload = json.loads(transport.call_args.args[0].content)
            assert payload["messages"][-1]["content"] == result
            if masked:
                assert result == output
                assert tool.attributes["traceroot.span.output"] == output
            else:
                assert result.startswith("Tool execution failed: ")
            assert "private-key" not in str(warning.call_args_list)


def _check_outcomes(exporter: "InMemorySpanExporter") -> None:
    import traceroot  # type: ignore[import]
    from opentelemetry import trace  # type: ignore[import]

    from camel.agents import ChatAgent
    from camel.models import StubModel
    from camel.terminators import ResponseWordsTerminator
    from camel.types import ChatCompletion, ModelType

    traceroot.initialize()
    limited = ChatAgent(model=StubModel(ModelType.STUB))
    with (
        traceroot.using_attributes(metadata={"limit": 1024}, tags=["limited"]),
        patch.object(
            limited.memory,
            "get_context",
            side_effect=RuntimeError("Context size exceeded", 1024),
        ),
    ):
        assert limited.step("Hello").terminated

    # A normal terminator can stop the agent with several valid answers.
    agent = ChatAgent(
        model=StubModel(ModelType.STUB),
        response_terminators=[ResponseWordsTerminator({"First": 1})],
    )
    reply = _completion("First").json()
    second = _completion("Second").json()["choices"][0]
    reply["choices"].append({**second, "index": 1})
    with patch.object(
        agent.model_backend, "run", return_value=ChatCompletion(**reply)
    ):
        response = agent.step("Give two answers")
    assert response.terminated
    assert [msg.content for msg in response.msgs] == ["First", "Second"]

    # Force the waiting caller to time out without relying on sleeps.
    nested = ChatAgent(model=StubModel(ModelType.STUB), step_timeout=5)
    with (
        patch("concurrent.futures.Future.result", side_effect=TimeoutError),
        pytest.raises(TimeoutError, match="Step timed out"),
    ):
        nested.step("Hello")
    traceroot.flush()
    exceeded, completed, timed_out = (
        s for s in exporter.get_finished_spans() if s.name == "ChatAgent.step"
    )
    assert exceeded.status.status_code == trace.StatusCode.ERROR
    assert exceeded.attributes is not None
    assert "traceroot.span.output" not in exceeded.attributes
    metadata = json.loads(str(exceeded.attributes["traceroot.span.metadata"]))
    assert metadata["termination_reasons"] == ["max_tokens_exceeded"]
    assert metadata["metadata"] == {"limit": 1024}
    assert metadata["tag.tags"] == ["limited"]
    assert completed.status.status_code != trace.StatusCode.ERROR
    assert completed.attributes is not None
    assert json.loads(str(completed.attributes["traceroot.span.output"])) == [
        "First",
        "Second",
    ]
    assert timed_out.status.status_code == trace.StatusCode.ERROR
    assert timed_out.attributes is not None
    assert "traceroot.span.output" not in timed_out.attributes


async def _check_paths(exporter: "InMemorySpanExporter") -> None:
    import traceroot
    from opentelemetry import trace

    traceroot.initialize(integrations=[traceroot.Integration.OPENAI])
    await _check_structured(exporter)
    marker = "private-receipt-789"

    def fail_receipt() -> None:
        r"""Simulate a sensitive tool failure."""
        raise RuntimeError(marker)

    for asynchronous in (False, True):
        for stream in (False, True):
            exporter.clear()
            agent = _agent(stream, tools=[fail_receipt], mask_tool_output=True)
            transport = (
                "httpx.AsyncHTTPTransport.handle_async_request"
                if asynchronous
                else "httpx.HTTPTransport.handle_request"
            )
            replies = [_completion(tool="fail_receipt"), _completion("Done")]
            if stream:
                replies = [_stream_response(reply) for reply in replies]
            with (
                patch(transport, side_effect=replies) as http,
                patch("camel.agents.chat_agent.logger.warning") as warning,
            ):
                response = (
                    await agent.astep("Check")
                    if asynchronous
                    else agent.step("Check")
                )
                if stream:
                    response = (
                        await response if asynchronous else list(response)[-1]
                    )
                assert response.info["tool_calls"]
                assert warning.called
                assert http.call_count == 2
                assert marker not in str(warning.call_args_list)
                payload = http.call_args.args[0].content.decode()
                assert marker not in payload
                assert "Tool execution failed" in payload

            # No sleep, second flush or GC. Keep the agent and replies alive.
            traceroot.flush()
            spans = exporter.get_finished_spans()
            assert all(marker not in span.to_json() for span in spans)
            root, first, tool, last = sorted(
                spans, key=lambda s: s.start_time or 0
            )
            assert root.attributes is not None
            assert root.attributes["traceroot.span.type"] == "agent"
            assert root.attributes["traceroot.span.output"] == "Done"
            assert root.status.status_code != trace.StatusCode.ERROR
            for child in (first, tool, last):
                assert (
                    child.parent
                    and child.parent.span_id == root.context.span_id
                )
                assert child.context.trace_id == root.context.trace_id
            assert tool.name == "fail_receipt"
            assert tool.status.status_code == trace.StatusCode.ERROR
            assert tool.attributes is not None
            assert "Tool execution failed" in str(
                tool.attributes["traceroot.span.output"]
            )
            for model in (first, last):
                assert model.attributes is not None
                assert model.attributes["openinference.span.kind"] == "LLM"
                assert model.attributes["output.value"]


async def _check_close(exporter: "InMemorySpanExporter") -> None:
    import traceroot
    from opentelemetry import trace

    traceroot.initialize(integrations=[traceroot.Integration.OPENAI])

    def check_closed(tool: bool = False) -> None:
        traceroot.flush()
        spans = exporter.get_finished_spans()
        # Complete both the still-open model and its agent on first flush.
        assert len(spans) == (3 if tool else 2)
        (root,) = [s for s in spans if s.parent is None]
        assert root.attributes is not None
        assert root.attributes["traceroot.span.type"] == "agent"
        assert any(s.name == "ChatCompletion" for s in spans)
        if tool:
            assert any(s.name == "wait_for_cancellation" for s in spans)
        assert not trace.get_current_span().is_recording()
        exporter.clear()

    with patch(
        "httpx.HTTPTransport.handle_request",
        return_value=_stream_response(_completion("Hello")),
    ):
        stream = _agent(True).step("Hello")
        it = iter(stream)
        next(it)
        assert not trace.get_current_span().is_recording()
        stream.close()
        stream.close()
        check_closed()
    with patch(
        "httpx.AsyncHTTPTransport.handle_async_request",
        return_value=_stream_response(_completion("Hello")),
    ):
        stream = await _agent(True).astep("Hello")
        async for _ in stream:
            break
        assert not trace.get_current_span().is_recording()
        await asyncio.gather(stream.aclose(), stream.aclose())
        check_closed()

    started = asyncio.Event()

    async def wait_for_cancellation() -> None:
        r"""Wait for cancellation of an in-flight tool."""
        started.set()
        await asyncio.Event().wait()

    with patch(
        "httpx.AsyncHTTPTransport.handle_async_request",
        return_value=_stream_response(
            _completion(tool="wait_for_cancellation")
        ),
    ):
        stream = await _agent(True, tools=[wait_for_cancellation]).astep(
            "Wait"
        )
        task = asyncio.ensure_future(stream)
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        check_closed(tool=True)


async def _check_structured(exporter: "InMemorySpanExporter") -> None:
    import traceroot
    from pydantic import BaseModel

    class Answer(BaseModel):
        value: str

    # The final event repeats the complete JSON after the content deltas.
    answer = '{"value":"ok"}'
    with (
        patch(
            "httpx.HTTPTransport.handle_request",
            return_value=_stream_response(_completion(answer)),
        ),
        patch(
            "httpx.AsyncHTTPTransport.handle_async_request",
            return_value=_stream_response(_completion(answer)),
        ),
    ):
        list(_agent(True).step("JSON", response_format=Answer))
        response = await _agent(True).astep("JSON", response_format=Answer)
        await response
    traceroot.flush()
    spans = exporter.get_finished_spans()
    assert len(spans) == 4
    for model, agent in (spans[:2], spans[2:]):
        assert model.parent and model.parent.span_id == agent.context.span_id
        assert agent.attributes is not None
        assert agent.attributes["traceroot.span.output"] == answer
    exporter.clear()


async def _check_sessions(exporter: "InMemorySpanExporter") -> None:
    import traceroot

    traceroot.initialize()
    await _check_structured(exporter)
    agent = _agent(False)
    with (
        patch(
            "httpx.HTTPTransport.handle_request",
            side_effect=[_completion("One"), _completion("Three")],
        ),
        patch(
            "httpx.AsyncHTTPTransport.handle_async_request",
            return_value=_completion("Two"),
        ),
    ):
        agent.step("One")
        await agent.astep("Two")
        with traceroot.using_attributes(session_id="caller"):
            agent.step("Three")
    traceroot.flush()
    spans = exporter.get_finished_spans()
    agents = [
        s
        for s in spans
        if (s.attributes or {}).get("traceroot.span.type") == "agent"
    ]
    session_ids = [
        (s.attributes or {})["traceroot.trace.session_id"] for s in agents
    ]
    assert session_ids == [
        agent.agent_id,
        agent.agent_id,
        "caller",
    ]
    for root in agents:
        assert root.attributes is not None
        meta = json.loads(str(root.attributes["traceroot.span.metadata"]))
        assert meta["agent_id"] == agent.agent_id
        assert meta["source"] == "camel"
        (model,) = [
            s
            for s in spans
            if s.parent and s.parent.span_id == root.context.span_id
        ]
        assert model.attributes is not None
        assert model.attributes["traceroot.span.type"] == "llm"
        assert (
            model.attributes["traceroot.span.output"]
            == root.attributes["traceroot.span.output"]
        )

    # Interleave two lazy streams. Neither may inherit the other's parent.
    exporter.clear()
    with patch(
        "httpx.AsyncHTTPTransport.handle_async_request",
        side_effect=[_stream_response(_completion(x)) for x in ("A", "B")],
    ):
        with traceroot.using_attributes(session_id="first"):
            left = await _agent(True).astep("Left")
        right = await _agent(True).astep("Right")
        iterator = aiter(left)
        await anext(iterator)
        await right
        async for _ in iterator:
            pass
    traceroot.flush()
    right_model, right_agent, left_model, left_agent = (
        exporter.get_finished_spans()
    )
    for model, root in ((right_model, right_agent), (left_model, left_agent)):
        assert root.parent is None
        assert model.parent and model.parent.span_id == root.context.span_id
        assert model.attributes is not None
        assert root.attributes is not None
        assert (
            model.attributes["traceroot.span.output"]
            == root.attributes["traceroot.span.output"]
        )
    assert right_agent.attributes is not None
    assert left_agent.attributes is not None
    assert right_agent.attributes["traceroot.span.output"] == "B"
    assert left_agent.attributes["traceroot.span.output"] == "A"
    assert left_agent.attributes["traceroot.trace.session_id"] == "first"


async def _check_providers(exporter: "InMemorySpanExporter") -> None:
    import boto3
    import traceroot
    from botocore.stub import Stubber

    from camel.agents import ChatAgent
    from camel.models import AnthropicModel, CohereModel
    from camel.models.aws_bedrock_converse_model import AWSBedrockConverseModel
    from camel.models.stub_model import StubTokenCounter
    from camel.types import ModelType

    traceroot.initialize(
        integrations=[
            traceroot.Integration.OPENAI,
            traceroot.Integration.BEDROCK,
        ]
    )

    async def check(model, native: bool = False) -> None:
        agent = ChatAgent(model=model)
        assert agent.step("Hello").msg.content == "Hi"
        assert (await agent.astep("Again")).msg.content == "Hi"
        traceroot.flush()
        spans = exporter.get_finished_spans()
        assert len(spans) == 4, [s.name for s in spans]
        for llm, root in (spans[:2], spans[2:]):
            assert llm.parent and llm.parent.span_id == root.context.span_id
            assert llm.attributes is not None
            if native:
                assert llm.attributes["openinference.span.kind"] == "LLM"
            else:
                assert llm.attributes["traceroot.span.type"] == "llm"
                assert llm.attributes["traceroot.span.output"] == "Hi"
                assert "Hello" in str(llm.attributes["traceroot.span.input"])
        exporter.clear()

    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": "Hi"}],
    }
    for backend, model_type, reply in (
        (
            CohereModel,
            ModelType.COHERE_COMMAND_R,
            {
                "id": "response",
                "message": message,
                "finish_reason": "COMPLETE",
                "usage": {"tokens": {"input_tokens": 4, "output_tokens": 1}},
            },
        ),
        (
            AnthropicModel,
            ModelType.CLAUDE_HAIKU_4_5,
            {
                **message,
                "id": "msg_test",
                "type": "message",
                "model": "claude-haiku-4-5",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 4, "output_tokens": 1},
            },
        ),
    ):
        with (
            patch(
                "httpx.HTTPTransport.handle_request",
                return_value=httpx.Response(200, json=reply),
            ),
            patch(
                "httpx.AsyncHTTPTransport.handle_async_request",
                return_value=httpx.Response(200, json=reply),
            ),
        ):
            await check(
                backend(
                    model_type,
                    api_key="test",
                    token_counter=StubTokenCounter(),
                )
            )

    client = boto3.client(
        "bedrock-runtime",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    with Stubber(client) as stub:
        for _ in range(2):
            stub.add_response(
                "converse",
                {
                    "output": {
                        "message": {
                            "role": "assistant",
                            "content": [{"text": "Hi"}],
                        }
                    },
                    "stopReason": "end_turn",
                    "metrics": {"latencyMs": 2},
                    "usage": {
                        "inputTokens": 4,
                        "outputTokens": 1,
                        "totalTokens": 5,
                    },
                },
            )
        await check(
            AWSBedrockConverseModel(
                ModelType.AWS_CLAUDE_3_HAIKU,
                region_name="us-east-1",
                bedrock_client=client,
                token_counter=StubTokenCounter(),
            ),
            native=True,
        )


if __name__ == "__main__":
    scenario = sys.argv.pop()
    if scenario == "compat":
        _check_compat()
        sys.exit(0)
    if scenario in ("model_disabled", "missing_sdk", "langfuse_precedence"):
        _check_inactive_model(scenario)
        sys.exit(0)
    if scenario.startswith("stream_"):
        from camel.utils import traceroot as integration

        assert integration.update_span is None
        if scenario == "stream_preview_sync":
            _check_preview_sync()
        elif scenario == "stream_preview_async":
            asyncio.run(_check_preview_async())
        else:
            asyncio.run(_check_async_stream_close())
        sys.exit(0)

    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # type: ignore[import]
        InMemorySpanExporter,
    )

    sink = InMemorySpanExporter()
    if scenario in ("missing_key", "configuration_disabled"):
        # A host application can export spans even when traceroot is off.
        from opentelemetry import trace
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor

        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(sink))
        trace.set_tracer_provider(provider)

    with patch(
        "traceroot.transport.span_processor.OTLPSpanExporter",
        return_value=sink,
    ):
        if scenario == "missing_key":
            _check_inactive_model(scenario)
            with trace.get_tracer(__name__).start_as_current_span("host"):
                _check_preview_sync()
                asyncio.run(_check_async_stream_close())
                with patch(
                    "httpx.HTTPTransport.handle_request",
                    return_value=_completion("Done"),
                ):
                    assert _agent(False).step("Answer").msg.content == "Done"
            (parent,) = sink.get_finished_spans()
            assert parent.name == "host" and not parent.attributes
        elif scenario.startswith("configuration"):
            _check_configuration(sink, scenario)
        elif scenario == "direct_model":
            asyncio.run(_check_direct_model(sink))
        elif scenario == "direct_model_native":
            asyncio.run(_check_direct_model(sink, native=True))
        elif scenario == "direct_model_close":
            asyncio.run(_check_direct_close(sink))
        elif scenario == "trace_contexts":
            asyncio.run(_check_trace_contexts(sink))
        elif scenario == "tools":
            _check_tools(sink)
        elif scenario == "paths":
            asyncio.run(_check_paths(sink))
        elif scenario == "close":
            asyncio.run(_check_close(sink))
        elif scenario == "fallback_usage":
            asyncio.run(_check_fallback_usage(sink))
        elif scenario == "fallback_stream_tools":
            asyncio.run(_check_fallback_stream_tools(sink))
        elif scenario == "fallback_reused_tool_index":
            asyncio.run(_check_fallback_stream_tools(sink, reuse_index=True))
        elif scenario == "nested_sessions":
            asyncio.run(_check_nested_sessions(sink))
        elif scenario == "providers":
            asyncio.run(_check_providers(sink))
        elif scenario == "sessions":
            asyncio.run(_check_sessions(sink))
        elif scenario == "outcomes":
            _check_outcomes(sink)
        else:
            _check_example(sink)
