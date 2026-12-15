# Trace a CAMEL agent with TraceRoot

Trace a single tool call or follow three agents through a workshop budget
decision. Each run produces one trace with the inputs, OpenAI requests,
tool arguments, results and final answer. Both examples use synchronous,
non-streaming `ChatAgent.step()` calls.

## Setup

From the root of this CAMEL checkout, install the local source and the
optional [TraceRoot Python SDK](https://traceroot.ai/docs/tracing/python-sdk).
The SDK requires Python 3.11 or later. This example uses Python 3.12.

```bash
uv venv --python 3.12
source .venv/bin/activate
uv pip install -e . 'traceroot==0.5.2'
```

Get a project API key from [TraceRoot](https://app.traceroot.ai) and an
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

For self-hosted TraceRoot, also set `TRACEROOT_HOST_URL` to the API origin,
for example `http://localhost:8000`, without an API path.

## Usage

For a single agent adding two numbers, run

```bash
python examples/debug/traceroot_example.py
```

For a comparison of two venues for 12 guests on a $450 budget, run

```bash
python examples/debug/traceroot_example.py --workshop
```

Both commands make billable OpenAI requests. A typical run makes two
requests for addition or ten for the workshop. The exact count can vary.
The workshop uses local sample prices and makes no bookings.

The script calls `traceroot.initialize` with `Integration.OPENAI` before
the first agent runs and calls `traceroot.flush()` before exit.

## What gets captured

Open **Tracing → Traces** in the project that owns the key. CAMEL captures
agent steps and tool executions. The SDK records the underlying OpenAI
requests. Model requests and the tools CAMEL runs in response appear as
siblings under the agent. A tool that raises an exception is marked
`ERROR` even if the agent recovers. A timed-out step is marked `ERROR`
without a final answer.

Use sample data. Tool arguments and results appear in the trace, so keep
credentials out of prompts and tool payloads.

### Addition

Expand **ChatAgent.step** to compare the tool result with the final answer.
The example checks that both equal `224102`.

```text
ChatAgent.step    Question and final answer
├── ChatCompletion    Requests the math_add tool
├── math_add          Input {"a": 222991, "b": 1111}, output 224102
└── ChatCompletion    Uses the result to answer
```

### Workshop

Expand **plan_workshop**. The example uses `@traceroot.observe()` to group
the steps. Each quote gets a fresh agent. They run in sequence, then a
third agent compares the verified totals and returns a structured decision.

```text
plan_workshop                         12 guests, budget $450
├── quote.Loft                        $180 + 12 × $24 = $468
│   └── ChatAgent.step
│       ├── ChatCompletion
│       ├── venue_rates
│       ├── ChatCompletion
│       ├── math_multiply
│       ├── ChatCompletion
│       ├── math_add
│       └── ChatCompletion
├── quote.Garden                      $240 + 12 × $16 = $432
│   └── ChatAgent.step                Same tools with Garden's rates
└── compare_quotes
    └── ChatAgent.step
        ├── ChatCompletion
        ├── math_subtract             $450 − $432 = $18
        └── ChatCompletion
```

Select **compare_quotes** to see both quotes in its input and
`{"venue":"Garden","total":432,"remaining":18}` in its output. In a run
with one request between each tool call, all 24 spans share one trace ID
across four kinds (4 general spans, 3 agents, 10 LLM requests and 7 tools).

### Troubleshooting

If the model skips a required tool or returns an unexpected quote, the
script reports it. Inspect the model request and tool arguments before
retrying. If no trace appears, check the project key, the host and the
tracing flags, then start a fresh Python process.
