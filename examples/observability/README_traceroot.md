# Trace a CAMEL agent with traceroot

This [example](traceroot_example.py) traces a single `ChatAgent.step()`
call. The agent asks OpenAI which tool to call, runs `math_add`, and
sends the result back to the model for the final answer.

## Quick start

From the CAMEL repository root, install CAMEL and the
[traceroot Python SDK](https://traceroot.ai/docs/tracing/python-sdk)
with Python 3.11 or later.

```bash
pip install -e . 'traceroot==0.5.2'
```

Use a project API key from
[traceroot Cloud](https://app.traceroot.ai) and an
[OpenAI API key](https://platform.openai.com/api-keys) with access to
GPT-5.4 mini. Set the variables before importing CAMEL. Langfuse takes
precedence if both integrations are enabled.

```bash
export TRACEROOT_ENABLED=true
export LANGFUSE_ENABLED=false
export TRACEROOT_API_KEY="your-project-api-key"
export OPENAI_API_KEY="your-openai-api-key"
```

For [self-hosted traceroot](https://traceroot.ai/docs/developer/self-hosting),
use a key from your instance and set `TRACEROOT_HOST_URL` to its API
origin, such as `http://localhost:8000`, without `/api/v1`.

Run the script in the same shell. A typical run makes two billable
OpenAI requests.

```bash
python examples/observability/traceroot_example.py
```

## View the trace

`ModelFactory.create()` initializes traceroot from the environment.
The script prints `traceroot status: ready` when the client is configured,
then prints the answer, `224102`.

Open **Tracing → Traces** in your project and expand `ChatAgent.step`.
For a run with one tool call, look for three child spans.

```text
ChatAgent.step
├── LLM call    Requests math_add
├── math_add    222991 + 1111 → 224102
└── LLM call    Uses the tool result to answer
```

CAMEL records the model spans in this example. For native OpenAI
instrumentation and checks on the tool result, see the
[debug example](../debug/README_traceroot.md).
