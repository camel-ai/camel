# Agent Hooks (`AGENT-HOOKS-0.1`) Integration for CAMEL

CAMEL provides an optional, framework-neutral governance adapter for
[Agent Hooks (`AGENT-HOOKS-0.1`)](https://github.com/responsibleai/agent-hooks)
so policies, content filters, approval gates, rate limiters, and
[Agent Control Specification (`agent-control-spec` 0.4)](https://github.com/responsibleai/agent-control-spec)
interceptors can govern `ChatAgent` without coupling CAMEL core to any vendor
or policy engine.

## Installation

`agent-hooks-sdk` is completely optional and not required for core `camel-ai`:

```bash
pip install "camel-ai[agent-hooks]"
```

For Rego / manifest policy enforcement with Agent Control Specification 0.4:

```bash
pip install "camel-ai[agent-hooks]" "agent-control-spec>=0.4.0b2,<0.5"
```

## Architecture

```mermaid
flowchart LR
    Caller[Caller: step / astep] --> Startup[agent_startup]
    Startup --> Input[input]
    Input -->|permitted| MemIn[Write user msg to memory]
    MemIn --> PreModel[pre_model_call]
    PreModel -->|permitted| Model[ModelBackend run / arun]
    Model -->|stream buffered if stream=True| PostModel[post_model_call]
    PostModel -->|tool calls| PreTool[pre_tool_call]
    PreTool -->|permitted| Tool[Internal Tool]
    Tool --> PostTool[post_tool_call]
    PostTool -->|next turn| PreModel
    PostModel -->|final reply| Output[output]
    Output -->|permitted| MemOut[Record final output]
    MemOut --> Shutdown[agent_shutdown]
```

## Eight Interception Points

| Point | Seam in `ChatAgent` | Transform Target | Fail-Closed Behavior |
| --- | --- | --- | --- |
| `agent_startup` | Start of governed step (session-scoped) | none | Raises `InterceptionBlocked`; no input written to memory |
| `input` | Before `update_memory(..., USER)` | `input` | Raises `InterceptionBlocked`; denied input never persisted |
| `pre_model_call` | Before `model_backend.run` / `arun` | `messages` | Raises `InterceptionBlocked`; model never invoked |
| `post_model_call` | Immediately after model response (stream buffered) | `response` | Raises `InterceptionBlocked`; response not persisted, tools not run |
| `pre_tool_call` | Before internal tool invocation | `tool_call.args` | Policy deny skips tool & returns safe constant; `host_error:*` halts step |
| `post_tool_call` | After tool invocation, before masking & memory | `tool_result.value` | Policy deny discards raw result & returns safe constant; `host_error:*` halts step |
| `output` | Before `_record_final_output` & return | `output` | Raises `InterceptionBlocked`; denied output never persisted or returned |
| `agent_shutdown` | `finally` of step (session-scoped) | none | Always emits audit record via `emit_unchecked` |

## Security & Operational Notes

- **Fail-closed defaults**: Zero registered interceptors in `enforce` mode,
  interceptor crashes/timeouts, malformed contexts, or invalid transform
  write-backs (`AgentHooksWriteBackError`) terminate the step rather than
  falling back to ungoverned execution.
- **Tool-seam posture (`terminate`)**: Policy denials at `pre_tool_call` /
  `post_tool_call` surface a redacted constant message to the model
  (`BLOCKED_TOOL_CALL_MESSAGE` / `BLOCKED_TOOL_RESULT_MESSAGE`) so internal
  policy rule names are not exposed to untrusted prompts, while keeping full
  reasons in `InterceptionRecord` and operator logs. Any `host_error:*` at the
  tool seam aborts the step.
- **Fail-closed streaming (`buffered_output: true`)**: When `stream=True` and
  `agent_hooks` is configured, model chunks are buffered internally (up to
  bounded chunk/character limits) until `post_model_call` and `output` permit
  the finalized response. No partial bytes egress ahead of a verdict. (Note:
  governed streaming runs through the non-streaming tool loop, so tool calls
  run sequentially without streaming-only parallel tool execution.)
- **External tools**: Tools registered in `external_tools` are mediated at
  both `post_model_call` and `pre_tool_call` before being returned to the
  caller; denied external calls are dropped and transformed arguments are
  returned post-transform. Because CAMEL does not execute external tools
  internally, `post_tool_call` is not emitted for them.
- **Three configuration paths**:
  - `create_agent_hooks_config(...)` — step-scoped session (supports
    `InterceptorBinding(interceptor, name=..., at=...)` for per-point binding
    such as `AcsInterceptor`).
  - `create_agent_hooks_config_from_emitter(emitter, builder)` — caller-owned
    multi-step session (skips per-step `agent_startup`/`agent_shutdown`).
  - `create_agent_hooks_config_from_declaration(...)` — loads and validates an
    `agent-hooks-declaration/1.0` document against CAMEL's `HostSurface` using
    binding kind `camel.interceptor`.

## Running the Local Ollama Example

```bash
ollama pull qwen2.5
python examples/hooks/agent_hooks_example.py
```

### Captured Output (`qwen2.5:latest` via local Ollama)

```text
--- 1. Allowed tool call (get_weather) ---
Response: The weather in Seattle is sunny with a temperature of 22C.

--- 2. Denied destructive tool call (delete_records) ---
WARNING - agent-hooks pre_tool_call denied (session=... seq=4 tool=delete_records call_id=... reason=destructive_tool_forbidden).
Response: I'm sorry, but I am unable to execute the delete_records function due to governance policies. This function is typically used to delete all records from a specified database table, which requires careful handling and usually needs to be done manually for safety reasons. If you need to proceed, please ensure you have a backup and understand the implications.

--- 3. Denied prompt-injection input (fails closed) ---
Blocked fail-closed at input reason= prompt_injection_detected

--- Audit summary ---
seq= 0 point=agent_startup    decision=allow     reason=-
seq= 1 point=input            decision=allow     reason=-
seq= 2 point=pre_model_call   decision=allow     reason=-
seq= 3 point=post_model_call  decision=allow     reason=-
seq= 4 point=pre_tool_call    decision=allow     reason=-
seq= 5 point=post_tool_call   decision=allow     reason=-
seq= 6 point=pre_model_call   decision=allow     reason=-
seq= 7 point=post_model_call  decision=allow     reason=-
seq= 8 point=output           decision=allow     reason=-
seq= 9 point=agent_shutdown   decision=allow     reason=-
seq= 0 point=agent_startup    decision=allow     reason=-
seq= 1 point=input            decision=allow     reason=-
seq= 2 point=pre_model_call   decision=allow     reason=-
seq= 3 point=post_model_call  decision=allow     reason=-
seq= 4 point=pre_tool_call    decision=deny      reason=destructive_tool_forbidden
seq= 5 point=pre_model_call   decision=allow     reason=-
seq= 6 point=post_model_call  decision=allow     reason=-
seq= 7 point=output           decision=allow     reason=-
seq= 8 point=agent_shutdown   decision=allow     reason=-
seq= 0 point=agent_startup    decision=allow     reason=-
seq= 1 point=input            decision=deny      reason=prompt_injection_detected
seq= 2 point=agent_shutdown   decision=allow     reason=-
```
