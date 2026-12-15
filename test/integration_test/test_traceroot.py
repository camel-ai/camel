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


@pytest.mark.parametrize("case", ["compat", "sum", "workshop", "tools"])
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


def _addition(answer: str) -> list[httpx.Response]:
    return [
        _completion(tool="math_add", a=222991, b=1111),
        _completion(answer),
    ]


def _run_example(replies: list[httpx.Response]) -> None:
    from camel.models.stub_model import StubTokenCounter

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

    _run_example(_addition("224102"))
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
        _run_example(_addition("999"))
    assert sdk.flush.call_count == 2


def _check_example(exporter: "InMemorySpanExporter", workshop: bool) -> None:
    from opentelemetry.sdk.trace import ReadableSpan  # type: ignore[import]

    if workshop:
        sys.argv.append("--workshop")
        replies = [
            _completion(tool="venue_rates", venue="Loft"),
            _completion(tool="math_multiply", a=12, b=24),
            _completion(tool="math_add", a=288, b=180),
            _completion("468"),
            _completion(tool="venue_rates", venue="Garden"),
            _completion(tool="math_multiply", a=12, b=16),
            _completion(tool="math_add", a=192, b=240),
            _completion("432"),
            _completion(tool="math_subtract", a=450, b=432),
            _completion('{"venue":"Garden","total":432,"remaining":18}'),
        ]
    else:
        replies = _addition("224102")
    _run_example(replies)
    spans = sorted(
        exporter.get_finished_spans(), key=lambda span: span.start_time or 0
    )
    root = spans[0]
    assert root.parent is None
    children: dict[int, list[ReadableSpan]] = {}
    for span in spans[1:]:
        assert span.context.trace_id == root.context.trace_id
        assert span.parent is not None
        children.setdefault(span.parent.span_id, []).append(span)

    if workshop:
        assert len(spans) == 24
        assert root.name == "plan_workshop"
        assert root.attributes["traceroot.span.type"] == "span"
        assert json.loads(str(root.attributes["traceroot.span.input"])) == {
            "guests": 12,
            "budget": 450,
        }
        assert json.loads(str(root.attributes["traceroot.span.output"])) == {
            "venue": "Garden",
            "total": 432,
            "remaining": 18,
        }
        stages = children[root.context.span_id]
        assert [stage.name for stage in stages] == [
            "quote.Loft",
            "quote.Garden",
            "compare_quotes",
        ]
        comparison = stages[-1].attributes["traceroot.span.input"]
        assert json.loads(str(comparison)) == {
            "quotes": {"Loft": 468, "Garden": 432},
            "budget": 450,
        }
        for stage, outputs in zip(
            stages,
            [
                [{"room": 180, "per_guest": 24}, 288, 468],
                [{"room": 240, "per_guest": 16}, 192, 432],
                [18],
            ],
        ):
            (agent,) = children[stage.context.span_id]
            assert agent.name == "ChatAgent.step"
            assert agent.attributes["traceroot.span.type"] == "agent"
            calls = children[agent.context.span_id]
            expected = (
                ["math_subtract"]
                if stage.name == "compare_quotes"
                else ["venue_rates", "math_multiply", "math_add"]
            )
            tools = calls[1::2]
            assert [tool.name for tool in tools] == expected
            assert all(call.name == "ChatCompletion" for call in calls[::2])
            assert all(
                tool.attributes["traceroot.span.type"] == "tool"
                for tool in tools
            )
            assert [
                json.loads(str(tool.attributes["traceroot.span.output"]))
                for tool in tools
            ] == outputs
    else:
        assert len(spans) == 4
        first, tool, last = children[root.context.span_id]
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

    models = [span for span in spans if span.name == "ChatCompletion"]
    assert len(models) == len(replies)
    for model in models:
        assert model.attributes["openinference.span.kind"] == "LLM"
        assert model.attributes["input.value"]
        assert model.attributes["output.value"]


def _check_tools(exporter: "InMemorySpanExporter") -> None:
    import traceroot  # type: ignore[import]
    from opentelemetry import trace  # type: ignore[import]
    from pydantic import BaseModel, SecretStr

    from camel.agents import ChatAgent
    from camel.models import StubModel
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

    # Exercise both tool failure branches and recovery in a timed step.
    for request, masked, output in [
        (_completion(tool="get_receipt", nested=False), False, "public"),
        (_completion(tool="get_receipt", nested=True), False, "public"),
        (_completion(tool="get_receipt", nested=False), True, "masked"),
        (_completion(tool="get_receipt"), False, "Tool execution failed"),
        (_completion(tool="missing"), False, "Tool execution failed"),
    ]:
        exporter.clear()
        with (
            patch(
                "httpx.HTTPTransport.handle_request",
                side_effect=[request, _completion("Done")],
            ),
            patch(
                "camel.models.openai_model.OpenAITokenCounter",
                return_value=StubTokenCounter(),
            ),
            trace.get_tracer(__name__).start_as_current_span("caller"),
        ):
            worker = ChatAgent(
                model=(ModelPlatformType.OPENAI, ModelType.GPT_5_4_MINI),
                tools=[get_receipt],
                mask_tool_output=masked,
                step_timeout=5,
            )
            assert worker.step("Check receipt").msgs[0].content == "Done"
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

    # Force the waiting caller to time out without relying on sleeps.
    exporter.clear()
    nested = ChatAgent(model=StubModel(ModelType.STUB), step_timeout=5)
    with (
        patch("concurrent.futures.Future.result", side_effect=TimeoutError),
        pytest.raises(TimeoutError, match="Step timed out"),
    ):
        nested.step("Hello")
    traceroot.flush()
    (timed_out,) = exporter.get_finished_spans()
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
        else:
            _check_example(sink, scenario == "workshop")
