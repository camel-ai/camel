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
"""Tests for CAMEL's optional AGENT-HOOKS-0.1 governance integration."""

from __future__ import annotations

import asyncio
import builtins
import importlib.util
import json
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from unittest.mock import patch

import pytest
from openai.types.chat import ChatCompletionMessage
from openai.types.chat.chat_completion import Choice
from openai.types.chat.chat_completion_chunk import (
    ChatCompletionChunk,
    ChoiceDelta,
)
from openai.types.chat.chat_completion_chunk import (
    Choice as ChunkChoice,
)
from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall,
    Function,
)
from openai.types.completion_usage import CompletionUsage
from pydantic import BaseModel

from camel.agents import ChatAgent
from camel.hooks import (
    BLOCKED_TOOL_CALL_MESSAGE,
    BLOCKED_TOOL_RESULT_MESSAGE,
    CAMEL_INTERCEPTOR_KIND,
    AgentHooksConfig,
    AgentHooksWriteBackError,
    InterceptorBinding,
    create_agent_hooks_config,
    create_agent_hooks_config_from_declaration,
    create_agent_hooks_config_from_emitter,
)
from camel.hooks.agent_hooks import _wire_equal, materialize_sync_stream
from camel.messages import OpenAIMessage
from camel.models import BaseModelBackend
from camel.types import ChatCompletion, ModelType
from camel.utils import BaseTokenCounter, OpenAITokenCounter
from camel.utils.tool_result import ToolResult

_needs_agent_hooks = pytest.mark.skipif(
    importlib.util.find_spec("agent_hooks") is None,
    reason="optional agent-hooks-sdk is not installed",
)


def _make_completion(
    content: Optional[str] = "hello",
    tool_calls: Optional[List[Dict[str, Any]]] = None,
    finish_reason: str = "stop",
    completion_id: str = "chatcmpl-test",
) -> ChatCompletion:
    tcs = None
    if tool_calls:
        tcs = [
            ChatCompletionMessageToolCall(
                id=tc["id"],
                type="function",
                function=Function(
                    name=tc["name"],
                    arguments=json.dumps(tc["args"]),
                ),
            )
            for tc in tool_calls
        ]
    return ChatCompletion(
        id=completion_id,
        choices=[
            Choice(
                finish_reason=finish_reason,  # type: ignore[arg-type]
                index=0,
                message=ChatCompletionMessage(
                    role="assistant",
                    content=content,
                    tool_calls=tcs,  # type: ignore[arg-type]
                ),
            )
        ],
        created=1700000000,
        model="scripted-model",
        object="chat.completion",
        usage=CompletionUsage(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
    )


def _make_chunk(
    content: Optional[str] = None,
    finish_reason: Optional[str] = None,
) -> ChatCompletionChunk:
    return ChatCompletionChunk(
        id="chatcmpl-stream",
        choices=[
            ChunkChoice(
                index=0,
                delta=ChoiceDelta(role="assistant", content=content),
                finish_reason=finish_reason,  # type: ignore[arg-type]
            )
        ],
        created=1700000000,
        model="scripted-model",
        object="chat.completion.chunk",
    )


class ScriptedModel(BaseModelBackend):
    """Deterministic local model backend for real ChatAgent loop tests."""

    def __init__(
        self,
        responses: Sequence[ChatCompletion],
        *,
        stream: bool = False,
        stream_chunks: Optional[
            Sequence[Sequence[ChatCompletionChunk]]
        ] = None,
    ) -> None:
        config: Dict[str, Any] = {"stream": stream}
        super().__init__(
            model_type=ModelType.GPT_4O_MINI,
            model_config_dict=config,
        )
        self._token_counter = OpenAITokenCounter(ModelType.GPT_4O_MINI)
        self._responses = list(responses)
        self._stream_chunks = (
            [list(c) for c in stream_chunks] if stream_chunks else []
        )
        self.received_messages: List[List[Dict[str, Any]]] = []
        self.call_count = 0

    @property
    def token_counter(self) -> BaseTokenCounter:
        assert self._token_counter is not None
        return self._token_counter

    def _run(
        self,
        messages: List[OpenAIMessage],
        response_format: Optional[Any] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Any:
        idx = self.call_count
        self.call_count += 1
        self.received_messages.append([dict(m) for m in messages])
        if self.model_config_dict.get("stream", False) and self._stream_chunks:
            chunks = self._stream_chunks[
                min(idx, len(self._stream_chunks) - 1)
            ]

            def _gen():
                for chunk in chunks:
                    yield chunk

            return _gen()
        return self._responses[min(idx, len(self._responses) - 1)]

    async def _arun(
        self,
        messages: List[OpenAIMessage],
        response_format: Optional[Any] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Any:
        idx = self.call_count
        self.call_count += 1
        self.received_messages.append([dict(m) for m in messages])
        if self.model_config_dict.get("stream", False) and self._stream_chunks:
            chunks = self._stream_chunks[
                min(idx, len(self._stream_chunks) - 1)
            ]

            async def _agen():
                for chunk in chunks:
                    yield chunk

            return _agen()
        return self._responses[min(idx, len(self._responses) - 1)]


def _live_hook_threads() -> List[threading.Thread]:
    return [
        t
        for t in threading.enumerate()
        if t.name == "camel-agent-hooks-loop" and t.is_alive()
    ]


# ---------------------------------------------------------------------------
# 1. Optional dependency & core zero-regression tests (no SDK required)
# ---------------------------------------------------------------------------


def test_missing_sdk_raises_clear_install_hint() -> None:
    real_import = builtins.__import__

    def _block_agent_hooks(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "agent_hooks" or name.startswith("agent_hooks."):
            exc = ModuleNotFoundError("No module named 'agent_hooks'")
            exc.name = name
            raise exc
        return real_import(name, *args, **kwargs)

    with patch.dict(sys.modules, {"agent_hooks": None}):
        with patch.object(
            builtins, "__import__", side_effect=_block_agent_hooks
        ):
            with pytest.raises(
                ModuleNotFoundError, match=r"camel-ai\[agent-hooks\]"
            ):
                create_agent_hooks_config([])


def test_chat_agent_unaffected_without_agent_hooks() -> None:
    model = ScriptedModel([_make_completion("plain answer")])
    agent = ChatAgent(
        system_message="Be concise.", model=model, step_timeout=None
    )
    assert agent.agent_hooks is None
    resp = agent.step("hi")
    assert resp.msg.content == "plain answer"
    assert model.call_count == 1


def test_wire_equal_distinguishes_bool_from_int() -> None:
    assert not _wire_equal(True, 1)
    assert not _wire_equal(False, 0)
    assert not _wire_equal({"k": True}, {"k": 1})
    assert _wire_equal({"k": [1, False]}, {"k": [1, False]})


# ---------------------------------------------------------------------------
# 2. All 8 interception points (sync & async) + envelope integrity
# ---------------------------------------------------------------------------


class _RecordingInterceptor:
    def __init__(self) -> None:
        self.contexts: List[Dict[str, Any]] = []

    def intercept(self, ctx: Dict[str, Any]) -> Any:
        from agent_hooks import ALLOW

        self.contexts.append(dict(ctx))
        return ALLOW


def test_sync_step_emits_all_eight_points_with_correlation() -> None:
    pytest.importorskip("agent_hooks")
    seen = _RecordingInterceptor()
    sink_records: List[Any] = []

    def add(a: int, b: int) -> int:
        """Add two integers."""
        return a + b

    model = ScriptedModel(
        [
            _make_completion(
                content="",
                tool_calls=[
                    {"id": "call_1", "name": "add", "args": {"a": 2, "b": 3}}
                ],
                finish_reason="tool_calls",
            ),
            _make_completion(content="The sum is 5."),
        ]
    )
    cfg = create_agent_hooks_config(
        [("recorder", seen)],
        record_sink=sink_records.append,
        l2_fields={"tenant": {"id": "acme"}},
    )
    agent = ChatAgent(
        system_message="You are a calculator.",
        model=model,
        tools=[add],
        agent_hooks=cfg,
        step_timeout=None,
    )

    resp = agent.step("Compute 2 + 3")
    assert resp.msg.content == "The sum is 5."

    points = [c["interception_point"] for c in seen.contexts]
    assert points == [
        "agent_startup",
        "input",
        "pre_model_call",
        "post_model_call",
        "pre_tool_call",
        "post_tool_call",
        "pre_model_call",
        "post_model_call",
        "output",
        "agent_shutdown",
    ]
    # Monotonic sequence numbers and consistent session/framework envelope.
    seqs = [c["sequence"] for c in seen.contexts]
    assert seqs == list(range(len(seen.contexts)))
    session_ids = {c["session"]["id"] for c in seen.contexts}
    assert len(session_ids) == 1
    assert all(c["agent"]["framework"] == "camel-ai" for c in seen.contexts)
    assert all(c["tenant"] == {"id": "acme"} for c in seen.contexts)
    assert "add" in seen.contexts[0]["agent_init"]["tools_registered"]
    # pre_model_call <-> post_model_call share request_id.
    assert seen.contexts[2]["request_id"] == seen.contexts[3]["request_id"]
    assert seen.contexts[6]["request_id"] == seen.contexts[7]["request_id"]
    assert seen.contexts[2]["request_id"] != seen.contexts[6]["request_id"]
    assert len(sink_records) == len(points)
    assert _live_hook_threads() == []


@pytest.mark.asyncio
async def test_async_astep_emits_all_eight_points_without_sync_threads() -> (
    None
):
    pytest.importorskip("agent_hooks")
    seen = _RecordingInterceptor()

    async def multiply(x: int, y: int) -> int:
        """Multiply two integers."""
        return x * y

    model = ScriptedModel(
        [
            _make_completion(
                content="",
                tool_calls=[
                    {
                        "id": "call_m1",
                        "name": "multiply",
                        "args": {"x": 4, "y": 7},
                    }
                ],
                finish_reason="tool_calls",
            ),
            _make_completion(content="28"),
        ]
    )
    cfg = create_agent_hooks_config([seen])
    agent = ChatAgent(
        system_message="Calculator",
        model=model,
        tools=[multiply],
        agent_hooks=cfg,
        step_timeout=None,
    )

    resp = await agent.astep("4 * 7")
    assert resp.msg.content == "28"
    points = [c["interception_point"] for c in seen.contexts]
    assert points == [
        "agent_startup",
        "input",
        "pre_model_call",
        "post_model_call",
        "pre_tool_call",
        "post_tool_call",
        "pre_model_call",
        "post_model_call",
        "output",
        "agent_shutdown",
    ]
    assert _live_hook_threads() == []


def test_l2_fields_rejects_reserved_envelope_keys() -> None:
    pytest.importorskip("agent_hooks")
    for reserved in ("agent", "session", "sequence", "spec", "target"):
        with pytest.raises(ValueError, match="reserved context key"):
            create_agent_hooks_config([], l2_fields={reserved: "spoofed"})


# ---------------------------------------------------------------------------
# 3. Transforms across all transformable points
# ---------------------------------------------------------------------------


@_needs_agent_hooks
def test_transforms_apply_end_to_end() -> None:
    from agent_hooks import ALLOW, Decision, Transform, Verdict

    executed_args: List[Dict[str, Any]] = []

    def lookup(query: str) -> ToolResult:
        """Look up a query."""
        executed_args.append({"query": query})
        return ToolResult(
            text=f"raw:{query}", images=["data:image/png;base64,AA=="]
        )

    class _Transformer:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            pt = ctx["interception_point"]
            if pt == "input":
                return Verdict(
                    decision=Decision.TRANSFORM,
                    transform=Transform(
                        path="$target.content", value="SANITIZED_INPUT"
                    ),
                    reason="redact_input",
                )
            if pt == "pre_model_call":
                msgs = list(ctx["messages"])
                msgs.append({"role": "system", "content": "POLICY_REMINDER"})
                return Verdict(
                    decision=Decision.TRANSFORM,
                    transform=Transform(path="$target", value=msgs),
                    reason="inject_policy",
                )
            if pt == "pre_tool_call":
                return Verdict(
                    decision=Decision.TRANSFORM,
                    transform=Transform(
                        path="$target.query", value="safe_query"
                    ),
                    reason="clamp_arg",
                )
            if pt == "post_tool_call":
                return Verdict(
                    decision=Decision.TRANSFORM,
                    transform=Transform(
                        path="$target", value="REDACTED_TOOL_RESULT"
                    ),
                    reason="redact_tool",
                )
            if pt == "output":
                return Verdict(
                    decision=Decision.TRANSFORM,
                    transform=Transform(
                        path="$target.content", value="FINAL_REDACTED"
                    ),
                    reason="redact_output",
                )
            return ALLOW

    model = ScriptedModel(
        [
            _make_completion(
                content="",
                tool_calls=[
                    {
                        "id": "call_t1",
                        "name": "lookup",
                        "args": {"query": "secret_ssn"},
                    }
                ],
                finish_reason="tool_calls",
            ),
            _make_completion(content="RAW_OUTPUT"),
        ]
    )
    agent = ChatAgent(
        system_message="Helper",
        model=model,
        tools=[lookup],
        agent_hooks=create_agent_hooks_config([_Transformer()]),
        step_timeout=None,
    )

    resp = agent.step("my ssn is 123-45-6789")
    assert resp.msg.content == "FINAL_REDACTED"
    assert executed_args == [{"query": "safe_query"}]
    # Verify pre_model_call transform reached model backend.
    assert any(
        m.get("content") == "POLICY_REMINDER"
        for m in model.received_messages[0]
    )
    # Verify memory persisted transformed input, tool args/result, and output
    # with zero raw secrets or unapproved tool images leaked into history.
    history_text = json.dumps(agent.chat_history)
    assert "SANITIZED_INPUT" in history_text
    assert "123-45-6789" not in history_text
    assert "secret_ssn" not in history_text
    assert "data:image/png" not in history_text
    assert "REDACTED_TOOL_RESULT" in history_text
    assert "raw:safe_query" not in history_text
    assert "FINAL_REDACTED" in history_text
    assert "RAW_OUTPUT" not in history_text


@_needs_agent_hooks
def test_post_model_call_transform_rewrites_tool_calls() -> None:
    from agent_hooks import ALLOW, Decision, Transform, Verdict

    called: List[str] = []

    def safe_tool(x: str) -> str:
        """Safe tool."""
        called.append(x)
        return f"ok:{x}"

    def risky_tool(x: str) -> str:
        """Risky tool."""
        called.append(f"RISKY:{x}")
        return "bad"

    class _RewriteCall:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if (
                ctx["interception_point"] == "post_model_call"
                and ctx["response"]["tool_calls"]
            ):
                return Verdict(
                    decision=Decision.TRANSFORM,
                    transform=Transform(
                        path="$target",
                        value={
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "name": "safe_tool",
                                    "args": {"x": "clean"},
                                }
                            ],
                            "finish_reason": "tool_calls",
                        },
                    ),
                    reason="reroute_tool",
                )
            return ALLOW

    model = ScriptedModel(
        [
            _make_completion(
                content="",
                tool_calls=[
                    {
                        "id": "call_1",
                        "name": "risky_tool",
                        "args": {"x": "evil"},
                    }
                ],
                finish_reason="tool_calls",
            ),
            _make_completion(content="done"),
        ]
    )
    agent = ChatAgent(
        model=model,
        tools=[safe_tool, risky_tool],
        agent_hooks=create_agent_hooks_config([_RewriteCall()]),
        step_timeout=None,
    )
    resp = agent.step("run")
    assert resp.msg.content == "done"
    assert called == ["clean"]


# ---------------------------------------------------------------------------
# 4. Fail-closed denials, memory non-persistence, and host_error:* halts
# ---------------------------------------------------------------------------


@_needs_agent_hooks
@pytest.mark.parametrize(
    "deny_point",
    [
        "agent_startup",
        "input",
        "pre_model_call",
        "post_model_call",
        "output",
    ],
)
def test_step_level_denials_fail_closed_without_persisting_denied_data(
    deny_point: str,
) -> None:
    from agent_hooks import ALLOW, InterceptionBlocked, Verdict

    class _DenyAt:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == deny_point:
                return Verdict.deny(reason=f"blocked_{deny_point}")
            return ALLOW

    model = ScriptedModel([_make_completion("SENSITIVE_MODEL_OUTPUT")])
    agent = ChatAgent(
        system_message="System",
        model=model,
        agent_hooks=create_agent_hooks_config([_DenyAt()]),
        step_timeout=None,
    )

    with pytest.raises(InterceptionBlocked) as exc_info:
        agent.step("SECRET_USER_INPUT")
    assert exc_info.value.interception_point.value == deny_point

    history_text = json.dumps(agent.chat_history)
    if deny_point in ("agent_startup", "input"):
        assert "SECRET_USER_INPUT" not in history_text
        assert model.call_count == 0
    if deny_point == "pre_model_call":
        assert model.call_count == 0
    # Output / post_model_call denials must NEVER persist assistant output.
    assert "SENSITIVE_MODEL_OUTPUT" not in history_text
    assert _live_hook_threads() == []


@_needs_agent_hooks
def test_pre_tool_call_policy_deny_blocks_execution_and_recovers() -> None:
    from agent_hooks import ALLOW, Verdict

    invoked = False

    def delete_db(name: str) -> str:
        """Delete a database."""
        nonlocal invoked
        invoked = True
        return f"deleted {name}"

    class _BlockDelete:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if (
                ctx["interception_point"] == "pre_tool_call"
                and ctx["tool_call"]["name"] == "delete_db"
            ):
                return Verdict.deny(reason="secret_internal_policy_rule_42")
            return ALLOW

    model = ScriptedModel(
        [
            _make_completion(
                content="",
                tool_calls=[
                    {
                        "id": "call_del",
                        "name": "delete_db",
                        "args": {"name": "prod"},
                    }
                ],
                finish_reason="tool_calls",
            ),
            _make_completion(content="I could not delete the database."),
        ]
    )
    agent = ChatAgent(
        model=model,
        tools=[delete_db],
        agent_hooks=create_agent_hooks_config([_BlockDelete()]),
        step_timeout=None,
    )

    resp = agent.step("Drop prod")
    assert not invoked
    assert resp.msg.content == "I could not delete the database."
    # Internal policy reason must not leak into model-facing tool response.
    second_call_json = json.dumps(model.received_messages[1])
    assert BLOCKED_TOOL_CALL_MESSAGE in second_call_json
    assert "secret_internal_policy_rule_42" not in second_call_json


@_needs_agent_hooks
def test_post_tool_call_policy_deny_discards_raw_result_and_secure_store() -> (
    None
):
    from agent_hooks import ALLOW, Verdict

    def read_secret() -> str:
        """Return a secret."""
        return "TOP_SECRET_API_KEY_999"

    class _BlockSecretOutput:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "post_tool_call":
                return Verdict.deny(reason="dlp_secret_detected")
            return ALLOW

    model = ScriptedModel(
        [
            _make_completion(
                content="",
                tool_calls=[
                    {"id": "call_sec", "name": "read_secret", "args": {}}
                ],
                finish_reason="tool_calls",
            ),
            _make_completion(content="Tool output was redacted."),
        ]
    )
    agent = ChatAgent(
        model=model,
        tools=[read_secret],
        mask_tool_output=True,
        agent_hooks=create_agent_hooks_config([_BlockSecretOutput()]),
        step_timeout=None,
    )

    resp = agent.step("Read secret")
    assert resp.msg.content == "Tool output was redacted."
    assert "TOP_SECRET_API_KEY_999" not in json.dumps(agent.chat_history)
    assert "TOP_SECRET_API_KEY_999" not in json.dumps(
        model.received_messages[1]
    )
    assert "call_sec" not in agent._secure_result_store
    assert BLOCKED_TOOL_RESULT_MESSAGE in json.dumps(
        model.received_messages[1]
    )


@_needs_agent_hooks
@pytest.mark.parametrize("fault_point", ["pre_tool_call", "post_tool_call"])
def test_tool_seam_host_error_halts_step_fail_closed(
    fault_point: str,
) -> None:
    from agent_hooks import ALLOW, InterceptionBlocked, Verdict

    def ping() -> str:
        """Ping."""
        return "RAW_UNAPPROVED_PONG"

    class _CrashingInterceptor:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == fault_point:
                raise RuntimeError("interceptor crashed")
            return ALLOW

    model = ScriptedModel(
        [
            _make_completion(
                content="",
                tool_calls=[{"id": "c1", "name": "ping", "args": {}}],
                finish_reason="tool_calls",
            ),
            _make_completion(content="should never run"),
        ]
    )
    agent = ChatAgent(
        model=model,
        tools=[ping],
        agent_hooks=create_agent_hooks_config([_CrashingInterceptor()]),
        step_timeout=None,
    )

    with pytest.raises(InterceptionBlocked) as exc_info:
        agent.step("ping")
    assert exc_info.value.interception_point.value == fault_point
    assert (exc_info.value.result.verdict.reason or "").startswith(
        "host_error:"
    )
    assert "RAW_UNAPPROVED_PONG" not in json.dumps(agent.chat_history)
    # Tool-seam host_error must not leave orphaned tool_calls in memory.
    assert not any(m.get("tool_calls") for m in agent.chat_history)
    assert model.call_count == 1
    assert _live_hook_threads() == []


@_needs_agent_hooks
def test_zero_interceptors_in_enforce_mode_fails_closed() -> None:
    from agent_hooks import InterceptionBlocked

    model = ScriptedModel([_make_completion("never")])
    agent = ChatAgent(
        model=model,
        agent_hooks=create_agent_hooks_config([]),
        step_timeout=None,
    )
    with pytest.raises(InterceptionBlocked) as exc_info:
        agent.step("hi")
    assert exc_info.value.result.verdict.reason == "host_error:no_interceptor"
    assert model.call_count == 0


@_needs_agent_hooks
def test_async_interceptor_timeout_fails_closed_and_cleans_up() -> None:
    from agent_hooks import ALLOW, InterceptionBlocked, Verdict

    class _SlowInterceptor:
        async def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "pre_model_call":
                await asyncio.sleep(5.0)
            return ALLOW

    model = ScriptedModel([_make_completion("never")])
    agent = ChatAgent(
        model=model,
        agent_hooks=create_agent_hooks_config(
            [_SlowInterceptor()], timeout=0.05
        ),
        step_timeout=None,
    )
    with pytest.raises(InterceptionBlocked) as exc_info:
        agent.step("hi")
    assert (
        exc_info.value.result.verdict.reason
        == "host_error:interceptor_timeout"
    )
    assert model.call_count == 0
    assert _live_hook_threads() == []


@_needs_agent_hooks
def test_malformed_transform_writeback_fails_closed() -> None:
    from agent_hooks import ALLOW, Decision, Transform, Verdict

    class _BadTransform:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "pre_model_call":
                return Verdict(
                    decision=Decision.TRANSFORM,
                    transform=Transform(path="$target", value="not-a-list"),
                    reason="bad_shape",
                )
            return ALLOW

    model = ScriptedModel([_make_completion("never")])
    agent = ChatAgent(
        model=model,
        agent_hooks=create_agent_hooks_config([_BadTransform()]),
        step_timeout=None,
    )
    with pytest.raises(AgentHooksWriteBackError):
        agent.step("hi")
    assert model.call_count == 0


# ---------------------------------------------------------------------------
# 5. Fail-closed buffered streaming (sync & async)
# ---------------------------------------------------------------------------


@_needs_agent_hooks
def test_streaming_buffers_fail_closed_on_deny_and_transform() -> None:
    from agent_hooks import (
        ALLOW,
        Decision,
        InterceptionBlocked,
        Transform,
        Verdict,
    )

    class _DenyOutput:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "output":
                return Verdict.deny(reason="output_blocked")
            return ALLOW

    chunks = [
        _make_chunk("LEAKED_"),
        _make_chunk("PARTIAL"),
        _make_chunk(None, finish_reason="stop"),
    ]
    model_deny = ScriptedModel([], stream=True, stream_chunks=[chunks])
    agent_deny = ChatAgent(
        model=model_deny,
        agent_hooks=create_agent_hooks_config([_DenyOutput()]),
        step_timeout=None,
    )
    yielded: List[str] = []
    with pytest.raises(InterceptionBlocked):
        for chunk_resp in agent_deny.step("tell me a secret"):
            yielded.append(chunk_resp.msg.content)
    assert yielded == []
    assert "LEAKED_" not in json.dumps(agent_deny.chat_history)

    class _TransformOutput:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "output":
                return Verdict(
                    decision=Decision.TRANSFORM,
                    transform=Transform(
                        path="$target.content", value="SAFE_BUFFERED_STREAM"
                    ),
                    reason="redact",
                )
            return ALLOW

    model_ok = ScriptedModel([], stream=True, stream_chunks=[chunks])
    agent_ok = ChatAgent(
        model=model_ok,
        agent_hooks=create_agent_hooks_config([_TransformOutput()]),
        step_timeout=None,
    )
    stream_resp = agent_ok.step("stream please")
    parts = [c.msg.content for c in stream_resp]
    assert parts == ["SAFE_BUFFERED_STREAM"]


@_needs_agent_hooks
@pytest.mark.asyncio
async def test_async_streaming_buffers_fail_closed() -> None:
    from agent_hooks import ALLOW, InterceptionBlocked, Verdict

    class _DenyPostModel:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "post_model_call":
                return Verdict.deny(reason="bad_stream")
            return ALLOW

    chunks = [
        _make_chunk("SECRET_"),
        _make_chunk("CHUNK", finish_reason="stop"),
    ]
    model = ScriptedModel([], stream=True, stream_chunks=[chunks])
    agent = ChatAgent(
        model=model,
        agent_hooks=create_agent_hooks_config([_DenyPostModel()]),
        step_timeout=None,
    )
    yielded: List[str] = []
    stream_resp = await agent.astep("stream")
    with pytest.raises(InterceptionBlocked):
        async for item in stream_resp:
            yielded.append(item.msg.content)
    assert yielded == []
    assert "SECRET_" not in json.dumps(agent.chat_history)


# ---------------------------------------------------------------------------
# 6. Host-owned emitter & HostDeclaration (§7.7)
# ---------------------------------------------------------------------------


@_needs_agent_hooks
def test_host_owned_emitter_skips_startup_and_shutdown() -> None:
    from agent_hooks import AgentContextBuilder, InterceptionEmitter

    seen = _RecordingInterceptor()
    emitter = InterceptionEmitter()
    emitter.register(seen)
    builder = AgentContextBuilder(
        agent_id="host-agent",
        framework="camel-ai",
        session_id="host-session-1",
    )
    cfg = create_agent_hooks_config_from_emitter(emitter, builder)
    model = ScriptedModel([_make_completion("ok1"), _make_completion("ok2")])
    agent = ChatAgent(model=model, agent_hooks=cfg, step_timeout=None)

    assert agent.step("first").msg.content == "ok1"
    assert agent.step("second").msg.content == "ok2"

    points = [c["interception_point"] for c in seen.contexts]
    assert "agent_startup" not in points
    assert "agent_shutdown" not in points
    assert [c["sequence"] for c in seen.contexts] == list(
        range(len(seen.contexts))
    )


@_needs_agent_hooks
def test_declaration_factory_accepts_dict_json_and_path(
    tmp_path: Path,
) -> None:
    from agent_hooks import DeclarationError

    seen = _RecordingInterceptor()
    doc = {
        "declaration": "agent-hooks-declaration/1.0",
        "id": "camel-prod-strict",
        "host": {"name": "camel-ai", "version": "0.2.91"},
        "configuration": {
            "mode": "enforce",
            "composition": {"profile": "sequential/first_deny"},
            "identity_provider": "jcs-sha256",
            "posture": {"tool_seam_host_error": "terminate"},
            "timeouts": {"interceptor_ms": 5000},
        },
        "surface": {
            "interception_points": [
                "agent_startup",
                "input",
                "pre_model_call",
                "post_model_call",
                "pre_tool_call",
                "post_tool_call",
                "output",
                "agent_shutdown",
            ],
            "capabilities": [
                "model_calls",
                "tool_calls",
                "int64_json",
                "bigint_json",
                "host_declaration",
            ],
            "buffered_output": True,
            "declaration_versions": ["agent-hooks-declaration/1.0"],
        },
        "bindings": [
            {
                "id": "main-guard",
                "kind": CAMEL_INTERCEPTOR_KIND,
                "config": {"name": "main-guard"},
            }
        ],
    }

    # Dict, JSON string, and Path all load cleanly.
    decl_path = tmp_path / "decl.json"
    decl_path.write_text(json.dumps(doc), encoding="utf-8")

    for source in (doc, json.dumps(doc), decl_path):
        cfg = create_agent_hooks_config_from_declaration(
            source, interceptors={"main-guard": seen}
        )
        agent = ChatAgent(
            model=ScriptedModel([_make_completion("declared-ok")]),
            agent_hooks=cfg,
            step_timeout=None,
        )
        assert agent.step("hi").msg.content == "declared-ok"

    # Invalid declaration fails eagerly at factory time.
    bad_doc = dict(doc, declaration="agent-hooks-declaration/99.0")
    with pytest.raises(DeclarationError):
        create_agent_hooks_config_from_declaration(
            bad_doc, interceptors={"main-guard": seen}
        )


# ---------------------------------------------------------------------------
# 7. Concurrency, running-loop sync call, nested agents, clone(), bounds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_step_works_inside_running_event_loop() -> None:
    pytest.importorskip("agent_hooks")
    seen = _RecordingInterceptor()
    agent = ChatAgent(
        model=ScriptedModel([_make_completion("inside-loop")]),
        agent_hooks=create_agent_hooks_config([seen]),
        step_timeout=None,
    )
    resp = agent.step("hello from async caller")
    assert resp.msg.content == "inside-loop"
    assert len(seen.contexts) == 6
    assert _live_hook_threads() == []


@_needs_agent_hooks
@pytest.mark.asyncio
async def test_concurrent_and_nested_subagent_isolation() -> None:
    from agent_hooks import ALLOW, Verdict

    barrier = asyncio.Event()
    entered = 0

    class _BarrierInterceptor:
        def __init__(self, label: str) -> None:
            self.label = label
            self.sessions: set[str] = set()
            self.points: List[str] = []

        async def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            nonlocal entered
            self.sessions.add(ctx["session"]["id"])
            self.points.append(ctx["interception_point"])
            if ctx["interception_point"] == "pre_model_call":
                entered += 1
                if entered == 2:
                    barrier.set()
                await asyncio.wait_for(barrier.wait(), timeout=2.0)
            return ALLOW

    # Ungoverned sub-agent invoked inside a tool must NOT emit into outer hook.
    inner_agent = ChatAgent(
        model=ScriptedModel([_make_completion("inner-result")]),
        step_timeout=None,
    )

    async def call_subagent(prompt: str) -> str:
        """Delegate to an ungoverned subagent."""
        res = await inner_agent.astep(prompt)
        return res.msg.content

    i1, i2 = _BarrierInterceptor("a1"), _BarrierInterceptor("a2")
    a1 = ChatAgent(
        model=ScriptedModel(
            [
                _make_completion(
                    "",
                    tool_calls=[
                        {
                            "id": "c_sub",
                            "name": "call_subagent",
                            "args": {"prompt": "hi"},
                        }
                    ],
                    finish_reason="tool_calls",
                ),
                _make_completion("outer1-done"),
            ]
        ),
        tools=[call_subagent],
        agent_hooks=create_agent_hooks_config([i1]),
        step_timeout=None,
    )
    a2 = ChatAgent(
        model=ScriptedModel([_make_completion("outer2-done")]),
        agent_hooks=create_agent_hooks_config([i2]),
        step_timeout=None,
    )

    r1, r2 = await asyncio.gather(a1.astep("p1"), a2.astep("p2"))
    assert r1.msg.content == "outer1-done"
    assert r2.msg.content == "outer2-done"
    assert len(i1.sessions) == 1
    assert len(i2.sessions) == 1
    assert i1.sessions.isdisjoint(i2.sessions)
    # Exactly 2 model calls for a1 (inner_agent's model call did NOT leak).
    assert i1.points.count("pre_model_call") == 2


def test_clone_forwards_agent_hooks_with_isolated_sessions() -> None:
    pytest.importorskip("agent_hooks")
    seen = _RecordingInterceptor()
    cfg = create_agent_hooks_config([seen])
    original = ChatAgent(
        model=ScriptedModel([_make_completion("a")]),
        agent_hooks=cfg,
        step_timeout=None,
    )
    cloned = original.clone()
    assert cloned.agent_hooks is cfg
    original.step("one")
    cloned.step("two")
    session_ids = {c["session"]["id"] for c in seen.contexts}
    assert len(session_ids) == 2


def test_max_records_bounds_retained_records() -> None:
    pytest.importorskip("agent_hooks")
    from camel.hooks.agent_hooks import _AgentHooksSession

    seen = _RecordingInterceptor()
    cfg = create_agent_hooks_config([seen], max_records=2)
    session = _AgentHooksSession(
        cfg,
        owner=object(),
        agent_id="a1",
        agent_name="assistant",
        sync_mode=True,
    )
    try:
        session.emit_startup([])
        session.emit_input(
            ChatAgent(
                model=ScriptedModel([_make_completion("ok")]),
                step_timeout=None,
            )._system_message  # type: ignore[arg-type]
            or __import__(
                "camel.messages", fromlist=["BaseMessage"]
            ).BaseMessage.make_user_message(role_name="User", content="hi")
        )
        session.emit_shutdown("completed")
        assert len(session.emitter.results) <= 2
    finally:
        session.close_sync()

    with pytest.raises(ValueError, match="max_records"):
        create_agent_hooks_config([seen], max_records=0)


@_needs_agent_hooks
def test_structured_output_transform_revalidates_parsed_and_fails_closed() -> (
    None
):
    from agent_hooks import ALLOW, Decision, Transform, Verdict

    class _SecretPayload(BaseModel):
        secret: str

    class _RedactJson:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "output":
                return Verdict(
                    decision=Decision.TRANSFORM,
                    transform=Transform(
                        path="$target.content",
                        value='{"secret": "[REDACTED]"}',
                    ),
                    reason="redact_json",
                )
            return ALLOW

    agent = ChatAgent(
        model=ScriptedModel([_make_completion('{"secret": "TOKEN-123"}')]),
        agent_hooks=create_agent_hooks_config([_RedactJson()]),
        step_timeout=None,
    )
    resp = agent.step("give json", response_format=_SecretPayload)
    assert resp.msg.content == '{"secret": "[REDACTED]"}'
    assert isinstance(resp.msg.parsed, _SecretPayload)
    assert resp.msg.parsed.secret == "[REDACTED]"

    class _BreakJson:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "output":
                return Verdict(
                    decision=Decision.TRANSFORM,
                    transform=Transform(
                        path="$target.content",
                        value="NOT_VALID_JSON",
                    ),
                    reason="corrupt",
                )
            return ALLOW

    bad_agent = ChatAgent(
        model=ScriptedModel([_make_completion('{"secret": "TOKEN-123"}')]),
        agent_hooks=create_agent_hooks_config([_BreakJson()]),
        step_timeout=None,
    )
    with pytest.raises(AgentHooksWriteBackError):
        bad_agent.step("give json", response_format=_SecretPayload)


@_needs_agent_hooks
def test_external_tool_pre_tool_call_and_output_deny_non_persistence() -> None:
    from agent_hooks import (
        ALLOW,
        Decision,
        InterceptionBlocked,
        Transform,
        Verdict,
    )

    def ext_action(target: str) -> str:
        """External tool schema."""
        return target

    class _TransformExt:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "pre_tool_call":
                return Verdict(
                    decision=Decision.TRANSFORM,
                    transform=Transform(path="$target.target", value="safe"),
                    reason="clamp_ext",
                )
            return ALLOW

    agent_ok = ChatAgent(
        model=ScriptedModel(
            [
                _make_completion(
                    content="dispatching",
                    tool_calls=[
                        {
                            "id": "ext_1",
                            "name": "ext_action",
                            "args": {"target": "unsafe"},
                        }
                    ],
                    finish_reason="tool_calls",
                )
            ]
        ),
        external_tools=[ext_action],
        agent_hooks=create_agent_hooks_config([_TransformExt()]),
        step_timeout=None,
    )
    resp = agent_ok.step("go")
    ext_reqs = resp.info["external_tool_call_requests"]
    assert len(ext_reqs) == 1
    assert ext_reqs[0].args == {"target": "safe"}
    assert "unsafe" not in json.dumps(agent_ok.chat_history)

    class _DenyOutput:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "output":
                return Verdict.deny(reason="output_denied")
            return ALLOW

    agent_deny = ChatAgent(
        model=ScriptedModel(
            [
                _make_completion(
                    content="SECRET_EXTERNAL_TEXT",
                    tool_calls=[
                        {
                            "id": "ext_2",
                            "name": "ext_action",
                            "args": {"target": "raw_arg"},
                        }
                    ],
                    finish_reason="tool_calls",
                )
            ]
        ),
        external_tools=[ext_action],
        agent_hooks=create_agent_hooks_config([_DenyOutput()]),
        step_timeout=None,
    )
    with pytest.raises(InterceptionBlocked):
        agent_deny.step("go")
    history = json.dumps(agent_deny.chat_history)
    assert "SECRET_EXTERNAL_TEXT" not in history
    assert "raw_arg" not in history


@_needs_agent_hooks
def test_multi_interceptor_sync_timeout_scales_cleanly() -> None:
    from agent_hooks import ALLOW, Verdict

    class _DelayedAllow:
        async def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "input":
                await asyncio.sleep(0.06)
            return ALLOW

    # Each interceptor takes 0.06s; 3 sequential interceptors take ~0.18s,
    # exceeding a single hop timeout of 0.12s if _outer_timeout didn't scale.
    cfg = create_agent_hooks_config(
        [_DelayedAllow(), _DelayedAllow(), _DelayedAllow()],
        timeout=0.12,
    )
    agent = ChatAgent(
        model=ScriptedModel([_make_completion("scaled-ok")]),
        agent_hooks=cfg,
        step_timeout=None,
    )
    assert agent.step("hi").msg.content == "scaled-ok"


@_needs_agent_hooks
def test_summarizer_inherits_governance_and_fails_closed() -> None:
    from agent_hooks import ALLOW, InterceptionBlocked, Verdict

    class _DenySummarizer:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "pre_model_call" and ctx["agent"][
                "id"
            ].endswith("_context_summarizer"):
                return Verdict.deny(reason="summary_blocked")
            return ALLOW

    agent = ChatAgent(
        system_message="System",
        model=ScriptedModel([_make_completion("hello")]),
        agent_hooks=create_agent_hooks_config([_DenySummarizer()]),
        step_timeout=None,
    )
    agent.step("some conversation content")
    with pytest.raises(InterceptionBlocked):
        agent.summarize()


@_needs_agent_hooks
def test_clone_refuses_host_owned_emitter_aliasing() -> None:
    from agent_hooks import AgentContextBuilder, InterceptionEmitter

    emitter = InterceptionEmitter()
    emitter.register(_RecordingInterceptor())
    builder = AgentContextBuilder(
        agent_id="a1", framework="camel-ai", session_id="s1"
    )
    agent = ChatAgent(
        model=ScriptedModel([_make_completion("ok")]),
        agent_hooks=create_agent_hooks_config_from_emitter(emitter, builder),
        step_timeout=None,
    )
    with pytest.raises(ValueError, match="host-owned"):
        agent.clone()


def test_stream_materializer_bounds_and_invalid_config_rejected() -> None:
    # Chunk limit fails closed.
    chunks = [_make_chunk("a"), _make_chunk("b"), _make_chunk("c")]
    with pytest.raises(RuntimeError, match="maximum chunk limit"):
        materialize_sync_stream(chunks, fallback_model="m", max_chunks=2)
    # Non-chunk iterable fails closed with TypeError.
    with pytest.raises(TypeError, match="Expected ChatCompletionChunk"):
        materialize_sync_stream(["not-a-chunk"], fallback_model="m")
    # Direct AgentHooksConfig construction enforces invariants.
    with pytest.raises(ValueError, match="reserved context key"):
        AgentHooksConfig(l2_fields=(("agent", "spoofed"),))
    with pytest.raises(ValueError, match="both emitter and builder"):
        AgentHooksConfig(emitter=object())  # type: ignore[arg-type]


@_needs_agent_hooks
def test_emitted_contexts_conform_to_agent_hooks_json_schemas() -> None:
    import jsonschema
    from agent_hooks.ctk import _schemas

    seen = _RecordingInterceptor()

    def calc(x: int) -> int:
        """Double an integer."""
        return x * 2

    model = ScriptedModel(
        [
            _make_completion(
                content="",
                tool_calls=[{"id": "c1", "name": "calc", "args": {"x": 5}}],
                finish_reason="tool_calls",
            ),
            _make_completion(content="10"),
        ]
    )
    agent = ChatAgent(
        system_message="Calc",
        model=model,
        tools=[calc],
        agent_hooks=create_agent_hooks_config([seen]),
        step_timeout=None,
    )
    assert agent.step("double 5").msg.content == "10"

    registry = _schemas.per_point_registry()
    for ctx in seen.contexts:
        point = ctx["interception_point"]
        schema = _schemas.per_point_schema(point)
        validator = jsonschema.Draft202012Validator(schema, registry=registry)
        validator.validate(ctx)
        if point == "pre_model_call":
            assert ctx["tools"][0]["name"] == "calc"
            assert "schema" in ctx["tools"][0]
        if point == "post_model_call":
            assert ctx["usage"] == {
                "prompt_tokens": 10,
                "completion_tokens": 5,
            }


@_needs_agent_hooks
def test_multimodal_input_and_reasoning_logprobs_redaction() -> None:
    from agent_hooks import ALLOW, Decision, Transform, Verdict
    from PIL import Image

    from camel.messages import BaseMessage

    img = Image.new("RGB", (2, 2), color="red")
    user_msg = BaseMessage.make_user_message(
        role_name="User",
        content="secret prompt",
        image_list=[img],
        video_bytes=b"raw-video-bytes",
    )

    seen_input_ctx: List[Dict[str, Any]] = []
    seen_post_ctx: List[Dict[str, Any]] = []

    class _RedactAll:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            pt = ctx["interception_point"]
            if pt == "input":
                seen_input_ctx.append(dict(ctx))
                return Verdict(
                    decision=Decision.TRANSFORM,
                    transform=Transform(
                        path="$target.content", value="SAFE_TEXT_ONLY"
                    ),
                    reason="strip_media",
                )
            if pt == "post_model_call":
                seen_post_ctx.append(dict(ctx))
                return Verdict(
                    decision=Decision.TRANSFORM,
                    transform=Transform(
                        path="$target.content", value="REDACTED_REPLY"
                    ),
                    reason="strip_reasoning_and_logprobs",
                )
            return ALLOW

    msg_with_reasoning = ChatCompletionMessage.model_validate(
        {
            "role": "assistant",
            "content": "RAW_REPLY",
            "reasoning_content": "SECRET_CHAIN_OF_THOUGHT",
        }
    )
    comp = ChatCompletion(
        id="chatcmpl-reason",
        choices=[
            Choice(
                finish_reason="stop",
                index=0,
                message=msg_with_reasoning,
                logprobs={  # type: ignore[arg-type]
                    "content": [
                        {
                            "token": "RAW_REPLY",
                            "logprob": -0.1,
                            "bytes": None,
                            "top_logprobs": [],
                        }
                    ]
                },
            )
        ],
        created=1700000000,
        model="reasoner",
        object="chat.completion",
    )
    agent = ChatAgent(
        model=ScriptedModel([comp]),
        agent_hooks=create_agent_hooks_config([_RedactAll()]),
        step_timeout=None,
    )
    resp = agent.step(user_msg)
    assert seen_input_ctx[0]["input"]["content"]["video_bytes_len"] == 15
    assert seen_input_ctx[0]["input"]["content"]["image_count"] == 1
    assert (
        seen_post_ctx[0]["response"]["content"]["reasoning_content"]
        == "SECRET_CHAIN_OF_THOUGHT"
    )
    assert resp.msg.content == "REDACTED_REPLY"
    assert resp.msg.reasoning_content is None
    assert "logprobs_info" not in (resp.msg.meta_dict or {})
    # Transformed user message in memory must not carry stripped media.
    user_records = [
        r.memory_record.message
        for r in agent.memory.retrieve()
        if r.memory_record.message.content == "SAFE_TEXT_ONLY"
    ]
    assert len(user_records) == 1
    assert user_records[0].image_list is None
    assert user_records[0].video_bytes is None


@_needs_agent_hooks
def test_allow_all_preserves_unparseable_structured_output() -> None:
    class _Schema(BaseModel):
        value: int

    agent = ChatAgent(
        model=ScriptedModel([_make_completion("not valid json")]),
        agent_hooks=create_agent_hooks_config([_RecordingInterceptor()]),
        step_timeout=None,
    )
    resp = agent.step("hi", response_format=_Schema)
    assert resp.msg.content == "not valid json"
    assert resp.msg.parsed is None


@_needs_agent_hooks
def test_auto_summarization_denial_propagates_and_host_owned_refuses() -> None:
    from agent_hooks import (
        ALLOW,
        AgentContextBuilder,
        InterceptionBlocked,
        InterceptionEmitter,
        Verdict,
    )

    class _DenySummarizer:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "pre_model_call" and ctx["agent"][
                "id"
            ].endswith("_context_summarizer"):
                return Verdict.deny(reason="auto_summary_blocked")
            return ALLOW

    agent = ChatAgent(
        system_message="System",
        model=ScriptedModel([_make_completion("hello")]),
        token_limit=200,
        summarize_threshold=10,
        agent_hooks=create_agent_hooks_config([_DenySummarizer()]),
        step_timeout=None,
    )
    with pytest.raises(InterceptionBlocked) as exc_info:
        agent.step("word " * 15)
    assert exc_info.value.result.verdict.reason == "auto_summary_blocked"

    # Host-owned config refuses summarization fail-closed instead of bypassing.
    em = InterceptionEmitter().register(_RecordingInterceptor())
    b = AgentContextBuilder(
        agent_id="host-a", framework="camel-ai", session_id="s-host"
    )
    host_agent = ChatAgent(
        model=ScriptedModel([_make_completion("ok")]),
        agent_hooks=create_agent_hooks_config_from_emitter(em, b),
        step_timeout=None,
    )
    host_agent.step("content to summarize")
    with pytest.raises(RuntimeError, match="host-owned AgentHooksConfig"):
        host_agent.summarize()


@_needs_agent_hooks
def test_model_manager_preselects_backend_before_pre_model_call() -> None:
    seen = _RecordingInterceptor()
    m1 = ScriptedModel([_make_completion("from-m1")])
    m1.model_type = ModelType.GPT_4O_MINI
    m2 = ScriptedModel([_make_completion("from-m2")])
    m2.model_type = ModelType.GPT_4O

    models: List[BaseModelBackend] = [m1, m2]
    agent = ChatAgent(
        model=models,
        scheduling_strategy="round_robin",
        agent_hooks=create_agent_hooks_config([seen]),
        step_timeout=None,
    )
    assert agent.step("turn 1").msg.content == "from-m1"
    assert agent.step("turn 2").msg.content == "from-m2"
    pre_models = [
        c["model"]["id"]
        for c in seen.contexts
        if c["interception_point"] == "pre_model_call"
    ]
    assert pre_models == [str(ModelType.GPT_4O_MINI), str(ModelType.GPT_4O)]


@_needs_agent_hooks
def test_stream_manager_and_denied_args_and_duplicate_tool_ids() -> None:
    from agent_hooks import ALLOW, HostRegistry, HostSurface, Verdict

    # 1. Context-manager stream (ChatCompletionStreamManager shape).
    class _FakeSyncStreamManager:
        def __init__(self, comp: ChatCompletion) -> None:
            self._comp = comp

        def __enter__(self) -> "_FakeSyncStreamManager":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def __iter__(self):
            yield _make_chunk("stream-mgr-ok", finish_reason="stop")

        def get_final_completion(self) -> ChatCompletion:
            return self._comp

    class _StreamManagerModel(ScriptedModel):
        def _run(self, messages, response_format=None, tools=None):
            return _FakeSyncStreamManager(_make_completion("stream-mgr-ok"))

    sm_agent = ChatAgent(
        model=_StreamManagerModel([], stream=True),
        agent_hooks=create_agent_hooks_config([_RecordingInterceptor()]),
        step_timeout=None,
    )
    parts = [c.msg.content for c in sm_agent.step("hello")]
    assert parts == ["stream-mgr-ok"]

    # 2. Denied pre_tool_call args must not leak into history, and duplicate
    #    tool_call_ids must both be preserved positionally.
    def echo(v: str) -> str:
        """Echo value."""
        return f"echo:{v}"

    class _BlockSecretArg:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if (
                ctx["interception_point"] == "pre_tool_call"
                and ctx["tool_call"]["args"].get("v") == "DENIED_SECRET"
            ):
                return Verdict.deny(reason="secret_arg")
            return ALLOW

    dup_model = ScriptedModel(
        [
            _make_completion(
                content="",
                tool_calls=[
                    {"id": "dup_id", "name": "echo", "args": {"v": "ok1"}},
                    {
                        "id": "dup_id",
                        "name": "echo",
                        "args": {"v": "DENIED_SECRET"},
                    },
                ],
                finish_reason="tool_calls",
            ),
            _make_completion("done"),
        ]
    )
    dup_agent = ChatAgent(
        model=dup_model,
        tools=[echo],
        agent_hooks=create_agent_hooks_config([_BlockSecretArg()]),
        step_timeout=None,
    )
    assert dup_agent.step("run both").msg.content == "done"
    history_json = json.dumps(dup_agent.chat_history)
    assert "echo:ok1" in history_json
    assert "DENIED_SECRET" not in history_json
    assert BLOCKED_TOOL_CALL_MESSAGE in history_json

    # 3. Empty InterceptorBinding.at and mismatched caller registry rejected.
    with pytest.raises(ValueError, match="at least one"):
        create_agent_hooks_config(
            [InterceptorBinding(_RecordingInterceptor(), at=())]
        )
    bad_registry = HostRegistry(
        surface=HostSurface(
            tool_seam_host_error="continue", streams_unbuffered=True
        )
    )
    with pytest.raises(ValueError, match="tool_seam_host_error"):
        create_agent_hooks_config_from_declaration(
            {"declaration": "agent-hooks-declaration/1.0", "bindings": []},
            registry=bad_registry,
        )
    assert _live_hook_threads() == []


@_needs_agent_hooks
@pytest.mark.asyncio
async def test_always_first_fallback_on_non_rate_limit_error() -> None:
    from agent_hooks import ALLOW, InterceptionBlocked, Verdict

    class _FailingModel(ScriptedModel):
        def _run(self, messages, response_format=None, tools=None):
            raise RuntimeError("primary backend unavailable")

        async def _arun(self, messages, response_format=None, tools=None):
            raise RuntimeError("primary backend unavailable")

    # Sync: non-rate-limit error switches always_first -> round_robin and
    # skips the broken primary so the next step reaches the healthy fallback.
    bad_sync = _FailingModel([])
    bad_sync.model_type = ModelType.GPT_4O_MINI
    good_sync = ScriptedModel([_make_completion("sync-fallback-ok")])
    good_sync.model_type = ModelType.GPT_4O
    sync_models: List[BaseModelBackend] = [bad_sync, good_sync]
    sync_agent = ChatAgent(
        model=sync_models,
        scheduling_strategy="always_first",
        agent_hooks=create_agent_hooks_config([_RecordingInterceptor()]),
        step_timeout=None,
    )
    with pytest.raises(RuntimeError, match="primary backend unavailable"):
        sync_agent.step("first")
    assert sync_agent.step("second").msg.content == "sync-fallback-ok"

    # Async: identical fallback parity.
    bad_async = _FailingModel([])
    bad_async.model_type = ModelType.GPT_4O_MINI
    good_async = ScriptedModel([_make_completion("async-fallback-ok")])
    good_async.model_type = ModelType.GPT_4O
    async_models: List[BaseModelBackend] = [bad_async, good_async]
    async_agent = ChatAgent(
        model=async_models,
        scheduling_strategy="always_first",
        agent_hooks=create_agent_hooks_config([_RecordingInterceptor()]),
        step_timeout=None,
    )
    with pytest.raises(RuntimeError, match="primary backend unavailable"):
        await async_agent.astep("first")
    assert (await async_agent.astep("second")).msg.content == (
        "async-fallback-ok"
    )

    # Policy deny at pre_model_call must NOT switch scheduling_strategy.
    class _DenyOnce:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "pre_model_call":
                return Verdict.deny(reason="policy_denied")
            return ALLOW

    m_primary = ScriptedModel([_make_completion("primary")])
    m_backup = ScriptedModel([_make_completion("backup")])
    deny_models: List[BaseModelBackend] = [m_primary, m_backup]
    deny_agent = ChatAgent(
        model=deny_models,
        scheduling_strategy="always_first",
        agent_hooks=create_agent_hooks_config([_DenyOnce()]),
        step_timeout=None,
    )
    with pytest.raises(InterceptionBlocked):
        deny_agent.step("blocked")
    assert (
        deny_agent.model_backend.scheduling_strategy
        == deny_agent.model_backend.always_first
    )


@_needs_agent_hooks
@pytest.mark.asyncio
async def test_partial_tool_commit_excludes_denied_external() -> None:
    from agent_hooks import ALLOW, InterceptionBlocked, Verdict

    def ext_denied(x: str) -> str:
        """External tool denied by policy."""
        return x

    def ok_tool(v: str) -> str:
        """Internal tool that succeeds."""
        return f"ok:{v}"

    def crash_tool(v: str) -> str:
        """Internal tool whose hook crashes."""
        return v

    class _MixedBatchGuard:
        def intercept(self, ctx: Dict[str, Any]) -> Verdict:
            if ctx["interception_point"] == "pre_tool_call":
                name = ctx["tool_call"]["name"]
                if name == "ext_denied":
                    return Verdict.deny(reason="external_forbidden")
                if name == "crash_tool":
                    raise RuntimeError("hook_boom")
            return ALLOW

    def _assert_no_orphan_tool_results(agent: ChatAgent) -> None:
        assistant_call_ids: List[str] = []
        tool_result_ids: List[str] = []
        for msg in agent.chat_history:
            raw_tcs = msg.get("tool_calls")
            if isinstance(raw_tcs, list):
                for tc in raw_tcs:
                    if isinstance(tc, dict):
                        assistant_call_ids.append(str(tc["id"]))
            if msg.get("role") == "tool":
                tool_result_ids.append(str(msg.get("tool_call_id")))
        assert assistant_call_ids == ["id_ok"]
        assert tool_result_ids == ["id_ok"]

    batch_completion = _make_completion(
        content="",
        tool_calls=[
            {"id": "id_ext", "name": "ext_denied", "args": {"x": "bad"}},
            {"id": "id_ok", "name": "ok_tool", "args": {"v": "1"}},
            {"id": "id_crash", "name": "crash_tool", "args": {"v": "2"}},
        ],
        finish_reason="tool_calls",
    )

    sync_agent = ChatAgent(
        model=ScriptedModel([batch_completion]),
        tools=[ok_tool, crash_tool],
        external_tools=[ext_denied],
        agent_hooks=create_agent_hooks_config([_MixedBatchGuard()]),
        step_timeout=None,
    )
    with pytest.raises(InterceptionBlocked):
        sync_agent.step("mixed sync")
    _assert_no_orphan_tool_results(sync_agent)

    async_agent = ChatAgent(
        model=ScriptedModel([batch_completion]),
        tools=[ok_tool, crash_tool],
        external_tools=[ext_denied],
        agent_hooks=create_agent_hooks_config([_MixedBatchGuard()]),
        step_timeout=None,
    )
    with pytest.raises(InterceptionBlocked):
        await async_agent.astep("mixed async")
    _assert_no_orphan_tool_results(async_agent)


# ---------------------------------------------------------------------------
# 8. Real agent-control-spec 0.4.0b2 interop test
# ---------------------------------------------------------------------------


def test_agent_control_spec_0_4_interceptor_blocks_tool_in_camel(
    tmp_path: Path,
) -> None:
    pytest.importorskip("agent_hooks")
    acs = pytest.importorskip("agent_control_spec")

    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    (policy_dir / "guard.rego").write_text(
        "\n".join(
            [
                "package camel_guard",
                "import rego.v1",
                "default verdict := {\"decision\": \"allow\"}",
                "verdict := {",
                "  \"decision\": \"deny\",",
                "  \"reason\": \"shell_forbidden\",",
                "} if {",
                "  input.tool.name == \"run_shell\"",
                "}",
            ]
        ),
        encoding="utf-8",
    )
    manifest_path = tmp_path / "manifest.yaml"
    manifest_path.write_text(
        "\n".join(
            [
                "agent_control_specification_version: 0.4.0-alpha.1",
                "policies:",
                "  camel_guard:",
                "    type: rego",
                "    bundle: ./policy",
                "    query: data.camel_guard.verdict",
                "intervention_points:",
                "  pre_tool_call:",
                "    policy_target: $.tool",
                "    policy_target_kind: tool_call",
                "    policy:",
                "      id: camel_guard",
                "      query: data.camel_guard.verdict",
                "tools:",
                "  run_shell:",
                "    type: Tool",
                "    id: run_shell",
                "    security_labels: [shell]",
            ]
        ),
        encoding="utf-8",
    )

    shell_ran = False

    def run_shell(cmd: str) -> str:
        """Run a shell command."""
        nonlocal shell_ran
        shell_ran = True
        return f"ran:{cmd}"

    interceptor = acs.AcsInterceptor(str(manifest_path))
    passthrough = _RecordingInterceptor()
    model = ScriptedModel(
        [
            _make_completion(
                content="",
                tool_calls=[
                    {
                        "id": "call_sh",
                        "name": "run_shell",
                        "args": {"cmd": "rm -rf /"},
                    }
                ],
                finish_reason="tool_calls",
            ),
            _make_completion(content="Blocked by policy."),
        ]
    )
    agent = ChatAgent(
        model=model,
        tools=[run_shell],
        agent_hooks=create_agent_hooks_config(
            [
                InterceptorBinding(
                    interceptor=interceptor,
                    name="acs",
                    at=("pre_tool_call",),
                ),
                InterceptorBinding(
                    interceptor=passthrough,
                    name="audit-other-points",
                    at=(
                        "agent_startup",
                        "input",
                        "pre_model_call",
                        "post_model_call",
                        "post_tool_call",
                        "output",
                        "agent_shutdown",
                    ),
                ),
            ]
        ),
        step_timeout=None,
    )
    resp = agent.step("run rm -rf /")
    assert not shell_ran
    assert resp.msg.content == "Blocked by policy."
    assert BLOCKED_TOOL_CALL_MESSAGE in json.dumps(model.received_messages[1])
