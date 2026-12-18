# Trace a CAMEL agent with traceroot

Trace one synchronous, non-streaming `ChatAgent.step()` call. The agent
uses CAMEL's `math_add` tool. The trace shows the question, OpenAI
requests, tool arguments, result and final answer.

## Setup

From the root of this CAMEL checkout, install the local source and the
optional [traceroot Python SDK](https://traceroot.ai/docs/tracing/python-sdk).
The SDK requires Python 3.11 or later. This example uses Python 3.12.

```bash
uv venv --python 3.12
source .venv/bin/activate
uv pip install -e . 'traceroot==0.5.2'
```

Get a project API key from [traceroot](https://app.traceroot.ai) and an
[OpenAI API key](https://platform.openai.com/api-keys) with access to
[GPT-5.4 mini](https://developers.openai.com/api/docs/models/gpt-5.4-mini).
Set the variables in the same shell **before importing CAMEL**. Langfuse
takes precedence when both tracing options are enabled.

```bash
export TRACEROOT_ENABLED=true
export LANGFUSE_ENABLED=false
export TRACEROOT_API_KEY="your-traceroot-project-key"
export OPENAI_API_KEY="your-openai-key"
```

For self-hosted traceroot, also set `TRACEROOT_HOST_URL` to the API origin,
for example `http://localhost:8000`, without an API path.

## Usage

For a single agent adding two numbers, run

```bash
python examples/debug/traceroot_example.py
```

A typical run makes two billable OpenAI requests. The script initializes
traceroot with `Integration.OPENAI` before calling the agent and calls
`traceroot.flush()` before exit.

## Other model backends

Initialize traceroot once, before creating the model clients. Enable the
integrations for the clients you use. For example, to trace both OpenAI
and AWS Bedrock Converse requests, use

```python
import traceroot

traceroot.initialize(
    integrations=[traceroot.Integration.OPENAI, traceroot.Integration.BEDROCK]
)
```

OpenAI-compatible backends that use the OpenAI client need
`Integration.OPENAI` for native request details. For Bedrock Converse
using boto3, use `Integration.BEDROCK`. If the SDK does not create an LLM
span, CAMEL records a model span with the messages and response instead.
This covers Cohere, which has no integration in traceroot 0.5.2, and
Anthropic when `Integration.ANTHROPIC` cannot instrument the client.
For example, OpenInference's Anthropic instrumentor 3.4.2 requires
`anthropic>=1.8.0`, while CAMEL uses `anthropic>=0.89,<0.90`.
Keep CAMEL's dependency constraints in place.

## What gets captured

Open **Tracing → Traces** in the project that owns the key. CAMEL captures
agent steps and tool executions. The SDK records the underlying OpenAI
requests. Model requests and the tools CAMEL runs in response appear as
siblings under the agent. A tool that raises an exception is marked
`ERROR` even if the agent recovers.

Both `step()` and `astep()` group turns by the agent's `agent_id`. To
share a session across agents, wrap calls in
`with traceroot.using_attributes(session_id="conversation-1"):`.
The agent ID remains available in the span metadata.

For streaming, finish iterating before calling `traceroot.flush()`.
If you stop early, call `response.close()` or `await response.aclose()`
in a `finally` block to close the stream and its spans immediately.

The agent span records a single answer as text or multiple answers as
an ordered JSON array. When CAMEL terminates a step, the span metadata
includes `termination_reasons`. A timeout or `max_tokens_exceeded` marks
the step as `ERROR` without a final answer.

With `mask_tool_output=True`, CAMEL hides tool results and replaces
failure details with `Tool execution failed` in CAMEL's warning log, the
tool span and the next model request. Tool arguments remain visible.
Use sample data and keep credentials out of prompts and tool payloads.

Expand **ChatAgent.step** to compare the tool result with the final answer.
The example checks that both equal `224102`.

```text
ChatAgent.step    Question and final answer
├── ChatCompletion    Requests the math_add tool
├── math_add          Input {"a": 222991, "b": 1111}, output 224102
└── ChatCompletion    Uses the result to answer
```

### Troubleshooting

If the tool result or final answer is incorrect, inspect the model request
and tool arguments. If no trace appears, check the project key, host and
tracing flags, then start a fresh Python process.
