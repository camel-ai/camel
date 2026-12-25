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
"""Official AGENT-HOOKS-0.1 Conformance Test Kit (CTK) run against CAMEL."""

from __future__ import annotations

import json
import uuid
from typing import Any, Callable, ClassVar, Dict, List, Optional, Union

import pytest
from openai.types.chat import ChatCompletionMessage
from openai.types.chat.chat_completion import Choice
from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall,
    Function,
)

from camel.agents import ChatAgent
from camel.hooks import (
    create_agent_hooks_config,
    create_agent_hooks_config_from_declaration,
    create_agent_hooks_config_from_emitter,
)
from camel.messages import BaseMessage, OpenAIMessage
from camel.models import BaseModelBackend
from camel.toolkits import FunctionTool
from camel.types import ChatCompletion, ModelType, RoleType
from camel.utils import BaseTokenCounter, OpenAITokenCounter

agent_hooks = pytest.importorskip("agent_hooks")
ctk_harness = pytest.importorskip("agent_hooks.ctk.harness")
ctk_runner = pytest.importorskip("agent_hooks.ctk.runner")
ctk_scripted = pytest.importorskip("agent_hooks.ctk.scripted")


class _CtkScriptedModel(BaseModelBackend):
    """Drives ChatAgent from a CTK vector's model_script."""

    def __init__(self, script: List[Any]) -> None:
        super().__init__(
            model_type=ModelType.GPT_4O_MINI,
            model_config_dict={"stream": False},
        )
        self._token_counter = OpenAITokenCounter(ModelType.GPT_4O_MINI)
        self._script = list(script)
        self._idx = 0

    @property
    def token_counter(self) -> BaseTokenCounter:
        assert self._token_counter is not None
        return self._token_counter

    def _next_completion(self) -> ChatCompletion:
        item = self._script[min(self._idx, len(self._script) - 1)]
        self._idx += 1
        tcs = None
        if item.tool_calls:
            tcs = [
                ChatCompletionMessageToolCall(
                    id=tc["id"],
                    type="function",
                    function=Function(
                        name=tc["name"],
                        arguments=json.dumps(tc["args"]),
                    ),
                )
                for tc in item.tool_calls
            ]
        return ChatCompletion(
            id=f"chatcmpl-ctk-{self._idx}",
            choices=[
                Choice(
                    finish_reason=item.finish_reason,
                    index=0,
                    message=ChatCompletionMessage(
                        role="assistant",
                        content=item.content,
                        tool_calls=tcs,  # type: ignore[arg-type]
                    ),
                )
            ],
            created=1700000000,
            model="ctk-scripted",
            object="chat.completion",
        )

    def _run(
        self,
        messages: List[OpenAIMessage],
        response_format: Optional[Any] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> ChatCompletion:
        return self._next_completion()

    async def _arun(
        self,
        messages: List[OpenAIMessage],
        response_format: Optional[Any] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> ChatCompletion:
        return self._next_completion()


def _make_ctk_tool(spec: Any, tool_log: List[Dict[str, Any]]) -> FunctionTool:
    def _fn(**kwargs: Any) -> Any:
        val, is_err = spec.invoke(kwargs)
        tool_log.append({"name": spec.name, "args": dict(kwargs)})
        if is_err:
            raise RuntimeError(str(val))
        return val

    _fn.__name__ = spec.name
    _fn.__doc__ = f"CTK tool {spec.name}."
    schema = {
        "type": "function",
        "function": {
            "name": spec.name,
            "description": f"CTK tool {spec.name}.",
            "parameters": {
                "type": "object",
                "properties": {
                    k: {"type": v if isinstance(v, str) else "string"}
                    for k, v in (spec.schema or {}).items()
                },
            },
        },
    }
    return FunctionTool(_fn, openai_tool_schema=schema)


class CamelChatAgentHarness:
    """CTK Harness implementation driving the real CAMEL ``ChatAgent``."""

    name: ClassVar[str] = "camel-ai"
    capabilities: ClassVar[set[Any]] = {
        ctk_harness.Capability.MODEL_CALLS,
        ctk_harness.Capability.TOOL_CALLS,
        ctk_harness.Capability.INT64_JSON,
        ctk_harness.Capability.BIGINT_JSON,
        ctk_harness.Capability.HOST_DECLARATION,
    }
    tool_seam_host_error: ClassVar[str] = "terminate"

    def __init__(self) -> None:
        self._scenario: Any = None
        self._config: Any = None
        self._records: List[Any] = []
        self._tool_log: List[Dict[str, Any]] = []
        self._host_owned_emitter: Any = None

    def host_surface(self) -> Any:
        return agent_hooks.HostSurface.from_capabilities(
            sorted(c.value for c in self.capabilities),
            self.tool_seam_host_error,
        )

    def declaration(self) -> Optional[Dict[str, Any]]:
        return None

    def setup(
        self,
        scenario: Any,
        interceptors: List[Any],
        resolver: Any,
        mode: Any,
        composition: Any,
        identity_provider: Optional[str],
        redact_for_approval: Optional[List[str]] = None,
    ) -> None:
        self._scenario = scenario
        self._records = []
        self._tool_log = []
        self._host_owned_emitter = None

        id_provider: Any = identity_provider
        if identity_provider == "ctk-fault":

            def _boom(_ctx: Any) -> str:
                raise RuntimeError("ctk scripted provider fault")

            id_provider = agent_hooks.IdentityProvider(
                name="ctk-fault", fn=_boom
            )

        if redact_for_approval:
            # Build a host-owned emitter with approval redactor configured.
            paths = list(redact_for_approval)
            emitter = agent_hooks.InterceptionEmitter(
                mode=mode,
                resolver=resolver,
                composition=composition,
                identity_provider=id_provider,
            )
            emitter.set_approval_redactor(
                lambda ctx: ctk_scripted.redact_paths(ctx, paths)
            )
            emitter.set_record_sink(self._records.append)
            for i in interceptors:
                emitter.register(i)
            builder = agent_hooks.AgentContextBuilder(
                agent_id="camel-ctk-agent",
                framework="camel-ai",
                session_id=str(uuid.uuid4()),
            )
            self._host_owned_emitter = (emitter, builder)
            self._config = create_agent_hooks_config_from_emitter(
                emitter, builder
            )
        else:
            self._config = create_agent_hooks_config(
                interceptors,
                resolver=resolver,
                mode=mode,
                composition=composition,
                identity_provider=id_provider,
                record_sink=self._records.append,
                max_records=None,
            )

    def setup_declared(
        self, scenario: Any, document: Dict[str, Any], registry: Any
    ) -> None:
        self._scenario = scenario
        self._records = []
        self._tool_log = []
        self._host_owned_emitter = None
        self._config = create_agent_hooks_config_from_declaration(
            document,
            registry=registry,
            record_sink=self._records.append,
        )

    async def run(self) -> Any:
        assert self._scenario is not None and self._config is not None
        s = self._scenario
        tools: List[Union[FunctionTool, Callable[..., Any]]] = [
            _make_ctk_tool(spec, self._tool_log) for spec in s.tools.values()
        ]
        model = _CtkScriptedModel(s.model_script)
        agent = ChatAgent(
            model=model,
            tools=tools,
            agent_hooks=self._config,
            step_timeout=None,
        )
        raw_content = s.input["content"]
        input_role = s.input.get("role", "user")
        if input_role == "user":
            role_type = RoleType.USER
        elif input_role == "system":
            role_type = RoleType.SYSTEM
        else:
            role_type = RoleType.ASSISTANT
        msg = BaseMessage(
            role_name=input_role,
            role_type=role_type,
            meta_dict={},
            content=raw_content
            if isinstance(raw_content, str)
            else str(raw_content),
        )

        outcome = ctk_harness.RunOutcome.COMPLETED
        final: Any = None
        try:
            if self._host_owned_emitter is not None:
                em, b = self._host_owned_emitter
                await em.emit(
                    b.agent_startup(tools_registered=sorted(s.tools.keys()))
                )
            resp = await agent.astep(msg)
            final = resp.msg.content
        except agent_hooks.InterceptionBlocked:
            outcome = ctk_harness.RunOutcome.BLOCKED
            final = None
        finally:
            if self._host_owned_emitter is not None:
                em, b = self._host_owned_emitter
                await em.emit_unchecked(
                    b.agent_shutdown(
                        reason=(
                            "completed"
                            if outcome is ctk_harness.RunOutcome.COMPLETED
                            else "error"
                        )
                    )
                )

        return ctk_harness.RunRecord(
            outcome=outcome,
            final_output=final,
            tool_invocations=list(self._tool_log),
            identities=[
                (r.input_identity, r.enforced_identity) for r in self._records
            ],
            records=[r.to_wire() for r in self._records],
        )

    def teardown(self) -> None:
        self._scenario = None
        self._config = None
        self._records = []
        self._tool_log = []
        self._host_owned_emitter = None


_ALL_VECTORS = ctk_runner.load_vectors()

#: Documented, security-driven deviation from a single CTK assertion:
#: AH-CTK-100 asserts the raw ``verdict.reason`` string appears in the next
#: model prompt after a ``post_tool_call`` denial. CAMEL intentionally
#: redacts the model-facing message to a safe constant
#: (``BLOCKED_TOOL_RESULT_MESSAGE``) so internal policy rule names cannot
#: leak to untrusted/prompt-injected models, while preserving the full
#: ``verdict.reason`` on ``InterceptionRecord`` and operator logs.
#: Non-incorporation of the denied tool result is verified directly in
#: ``test_post_tool_call_policy_deny_discards_raw_result_and_secure_store``.
_DECLARED_DEVIATIONS: Dict[str, str] = {
    "AH-CTK-100": (
        "Declared security deviation: CAMEL redacts raw verdict.reason from "
        "the model-facing blocked tool message to avoid leaking internal "
        "policy reasons; full reason is retained in InterceptionRecord."
    ),
}


def _project_vector_for_camel_profile(
    vector: Dict[str, Any],
) -> Dict[str, Any]:
    """Project declaration vector inputs onto CAMEL's declared posture
    (``tool_seam_host_error: "terminate"``) without altering ``expect``."""
    if "host_declaration" not in vector:
        return vector
    import copy

    projected = copy.deepcopy(vector)
    doc = projected.get("host_declaration")
    if isinstance(doc, dict):
        cfg = doc.get("configuration")
        if cfg is None:
            doc["configuration"] = {
                "posture": {"tool_seam_host_error": "terminate"}
            }
        elif isinstance(cfg, dict):
            posture = cfg.get("posture")
            if posture is None:
                cfg["posture"] = {"tool_seam_host_error": "terminate"}
            elif (
                isinstance(posture, dict)
                and posture.get("tool_seam_host_error") == "continue"
            ):
                posture["tool_seam_host_error"] = "terminate"
    return projected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "vector",
    _ALL_VECTORS,
    ids=[v["id"] for v in _ALL_VECTORS],
)
async def test_agent_hooks_ctk_vector(vector: Dict[str, Any]) -> None:
    vid = vector["id"]
    if vid in _DECLARED_DEVIATIONS:
        pytest.skip(_DECLARED_DEVIATIONS[vid])
    harness = CamelChatAgentHarness()
    result = await ctk_runner.run_vector(
        harness, _project_vector_for_camel_profile(vector)
    )
    if result.status == "skip":
        pytest.skip(result.detail or "outside declared host capabilities")
    assert result.status == "pass", (
        f"{result.id} ({result.title}) failed: {result.detail}; "
        + "; ".join(result.failures)
    )
