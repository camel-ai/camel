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
import os
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest


@pytest.mark.parametrize("case", ["compat", "sum", "tools", "outcomes"])
def test_traceroot(case: str) -> None:
    r"""Isolate import-time flags and OpenTelemetry's global provider."""
    if case != "compat":
        pytest.importorskip("traceroot", minversion="0.5.2")
    root = Path(__file__).resolve().parents[2]
    subprocess.run(
        [sys.executable, __file__, case],
        cwd=root,
        env={
            **os.environ,
            "PYTHONPATH": str(root),
            "PYTHON_DOTENV_DISABLED": "1",
            "TRACEROOT_ENABLED": "true",
            "LANGFUSE_ENABLED": "false",
            "TRACEROOT_API_KEY": "test",
            "TRACEROOT_HOST_URL": "https://traceroot.invalid",
            "OPENAI_API_KEY": "test",
            "OPENAI_API_BASE_URL": "https://openai.invalid/v1",
        },
        check=True,
        timeout=60,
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
            "observe",
            "update_current_span",
            "flush",
        ]
    )
    sdk.observe.return_value = lambda func: func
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
    assert root.attributes["traceroot.span.type"] == "agent"
    assert "222991" in str(root.attributes["traceroot.span.input"])
    assert root.attributes["traceroot.span.output"] == "224102"
    assert tool.name == "math_add"
    assert tool.attributes["traceroot.span.type"] == "tool"
    assert json.loads(str(tool.attributes["traceroot.span.input"])) == {
        "a": 222991,
        "b": 1111,
    }
    assert tool.attributes["traceroot.span.output"] == 224102
    assert "math_add" in str(first.attributes["input.value"])
    messages = json.loads(str(last.attributes["input.value"]))["messages"]
    assert messages[-1]["role"] == "tool"
    assert messages[-1]["content"] == "224102"

    for model in (first, last):
        assert model.name == "ChatCompletion"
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
    with patch.object(
        limited.memory,
        "get_context",
        side_effect=RuntimeError("Context size exceeded", 1024),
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
    exceeded, completed, timed_out = exporter.get_finished_spans()
    assert exceeded.status.status_code == trace.StatusCode.ERROR
    assert "traceroot.span.output" not in exceeded.attributes
    metadata = json.loads(str(exceeded.attributes["traceroot.span.metadata"]))
    assert metadata["termination_reasons"] == ["max_tokens_exceeded"]
    assert completed.status.status_code != trace.StatusCode.ERROR
    assert json.loads(str(completed.attributes["traceroot.span.output"])) == [
        "First",
        "Second",
    ]
    assert timed_out.status.status_code == trace.StatusCode.ERROR
    assert "traceroot.span.output" not in timed_out.attributes


if __name__ == "__main__":
    scenario = sys.argv.pop()
    if scenario == "compat":
        _check_compat()
        sys.exit(0)

    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # type: ignore[import]
        InMemorySpanExporter,
    )

    sink = InMemorySpanExporter()
    with patch(
        "traceroot.transport.span_processor.OTLPSpanExporter",
        return_value=sink,
    ):
        if scenario == "tools":
            _check_tools(sink)
        elif scenario == "outcomes":
            _check_outcomes(sink)
        else:
            _check_example(sink)
