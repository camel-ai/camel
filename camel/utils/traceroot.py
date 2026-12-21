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
"""Trace CAMEL agent steps, LLM calls, and tool calls with traceroot.

## Quick start

Use Python 3.11 or later. From the CAMEL repository root, install CAMEL
and the [traceroot Python SDK](https://traceroot.ai/docs/tracing/python-sdk).
Set the variables before importing CAMEL. Langfuse takes precedence if
both integrations are enabled.

```bash
pip install -e . 'traceroot==0.5.2'
export TRACEROOT_ENABLED=true
export LANGFUSE_ENABLED=false
export TRACEROOT_API_KEY="your-project-api-key"
export OPENAI_API_KEY="your-openai-api-key"
```

Use a project API key from [traceroot Cloud](https://app.traceroot.ai)
and an OpenAI API key with access to GPT-5.4 mini.

For [self-hosting](https://traceroot.ai/docs/developer/self-hosting),
use a key from your instance and set `TRACEROOT_HOST_URL` to its API
origin, such as `http://localhost:8000`, without `/api/v1`.

With tracing enabled, `ModelFactory.create()` initializes traceroot from
the environment. To instrument the OpenAI client, call
`configure_traceroot` before creating the first model or agent.

```python
import traceroot

from camel.agents import ChatAgent
from camel.types import ModelPlatformType, ModelType
from camel.utils import configure_traceroot, get_traceroot_status

if __name__ == "__main__":
    configure_traceroot(integrations=["openai"])
    print(get_traceroot_status()["reason"])
    try:
        agent = ChatAgent(
            model=(ModelPlatformType.OPENAI, ModelType.GPT_5_4_MINI)
        )
        print(agent.step("What is 2 + 3?").msg.content)
    finally:
        traceroot.flush()
```

The script prints `ready` when the client is configured, then prints the
model response. To verify the trace, open **Tracing → Traces** in your
project and expand `ChatAgent.step` to inspect the LLM span.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from importlib.metadata import PackageNotFoundError, version
from inspect import iscoroutinefunction
from threading import Lock
from time import time_ns
from types import TracebackType
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional, Union

from openai.lib.streaming.chat import (
    AsyncChatCompletionStream,
    AsyncChatCompletionStreamManager,
    ChatCompletionStream,
    ChatCompletionStreamManager,
)
from pydantic import BaseModel

from camel.logger import get_logger
from camel.types import ChatCompletionChunk
from camel.utils.commons import safe_model_dump
from camel.utils.langfuse import observe as noop_observe

if TYPE_CHECKING:
    from opentelemetry.context import Context  # type: ignore[import]

logger = get_logger(__name__)

_observe = noop_observe
update_span: Optional[Callable[..., None]] = None
sdk: Any = None
_client: Any = None
_client_lock = Lock()
_traceroot_enabled = os.getenv("TRACEROOT_ENABLED", "").lower() == "true"
_langfuse_enabled = os.getenv("LANGFUSE_ENABLED", "").lower() == "true"
if _traceroot_enabled and not _langfuse_enabled:
    try:
        import traceroot as sdk  # type: ignore[import,no-redef]

        _observe, update_span = sdk.observe, sdk.update_current_span
    except (ImportError, AttributeError):
        logger.warning("traceroot requires a compatible traceroot SDK.")


def get_client() -> Any:
    """Get the SDK client for tracing and retain it for status queries."""
    global _client
    if update_span is not None and _client is None:
        # Serialize the SDK's lazy initialization across CAMEL model creation.
        with _client_lock:
            if _client is None:
                _client = sdk.get_client()
    return _client


def configure_traceroot(
    api_key: Optional[str] = None,
    host_url: Optional[str] = None,
    enabled: Optional[bool] = None,
    integrations: Optional[list[str]] = None,
) -> None:
    r"""Configure traceroot for CAMEL models at application startup.

    Set `TRACEROOT_ENABLED=true` before importing CAMEL. On the first
    initialization, arguments override the corresponding environment
    variables. Later calls reuse the existing SDK client.

    Args:
        api_key (Optional[str]): Project API key. If omitted, the SDK
            reads `TRACEROOT_API_KEY`.
        host_url (Optional[str]): API origin. If omitted, the SDK uses
            `TRACEROOT_HOST_URL` or `https://app.traceroot.ai`.
        enabled (Optional[bool]): Enable span export. If omitted, CAMEL
            uses the value of `TRACEROOT_ENABLED` at import time.
        integrations (Optional[list[str]]): SDK integrations to enable,
            such as `["openai"]` or `["bedrock"]`.
    """
    global _client
    if _langfuse_enabled:
        return
    requested = _traceroot_enabled if enabled is None else enabled
    if update_span is None:
        if requested:
            if not _traceroot_enabled:
                raise RuntimeError(
                    "Set TRACEROOT_ENABLED=true before importing CAMEL."
                )
            raise ImportError("Install a compatible traceroot SDK.")
        return

    if all(
        value is None for value in (api_key, host_url, enabled, integrations)
    ):
        # Reuse an existing SDK client or initialize from the environment.
        try:
            get_client()
        except Exception:
            logger.warning("Failed to initialize traceroot from environment.")
        return

    with _client_lock:
        _client = sdk.initialize(
            api_key=api_key,
            host_url=host_url,
            enabled=requested,
            integrations=[sdk.Integration(item) for item in integrations]
            if integrations is not None
            else None,
        )


def is_traceroot_available() -> bool:
    """Check whether CAMEL has an enabled traceroot client."""
    return bool(
        _client is not None
        and _client.enabled
        and _client.span_processor is not None
    )


def get_traceroot_status() -> dict[str, Any]:
    r"""Report CAMEL's traceroot configuration without initializing the SDK.

    The configured state reflects a client initialized or used by CAMEL.
    Credentials are represented by their presence only.
    """
    try:
        sdk_version: Optional[str] = version("traceroot")
    except PackageNotFoundError:
        sdk_version = None

    env_flag = os.getenv("TRACEROOT_ENABLED")
    client = _client
    configured = client is not None and is_traceroot_available()
    enabled = update_span is not None and (client is None or client.enabled)
    has_api_key = bool(
        client.api_key
        if client is not None
        else os.getenv("TRACEROOT_API_KEY")
    )
    if _langfuse_enabled:
        reason = "langfuse_enabled"
    elif not _traceroot_enabled:
        reason = "disabled"
    elif update_span is None:
        reason = "sdk_unavailable"
    elif not has_api_key:
        reason = "missing_api_key"
    elif not enabled:
        reason = "disabled"
    else:
        reason = "ready" if configured else "not_initialized"

    return {
        "sdk_installed": sdk_version is not None,
        "sdk_version": sdk_version,
        "configured": configured,
        "enabled": enabled,
        "env_enabled": env_flag.lower() == "true" if env_flag else None,
        "has_api_key": has_api_key,
        "host_url": client.host_url
        if client is not None
        else os.getenv("TRACEROOT_HOST_URL", "https://app.traceroot.ai"),
        "current_session_id": session_id("") or None,
        "reason": reason,
    }


def tracing_enabled() -> bool:
    """Check the client at call time, after any startup configuration."""
    if update_span is None:
        return False
    try:
        client = get_client()
        return bool(client and client.enabled)
    except Exception:
        logger.warning("Failed to initialize traceroot.")
        return False


def observe(**options: Any) -> Callable:
    """Bypass the SDK decorator when disabled, even with a host tracer."""
    decorator = _observe(**options)
    if update_span is None:
        return decorator

    def decorate(func: Callable) -> Callable:
        traced = decorator(func)
        if iscoroutinefunction(func):

            @wraps(func)
            async def async_wrapper(*args, **kwargs):
                call = traced if tracing_enabled() else func
                return await call(*args, **kwargs)

            return async_wrapper

        @wraps(func)
        def wrapper(*args, **kwargs):
            call = traced if tracing_enabled() else func
            return call(*args, **kwargs)

        return wrapper

    return decorate


_inherited_session: ContextVar[Optional[str]] = ContextVar(
    "camel_traceroot_session", default=None
)


def session_id(default: str) -> str:
    """Read the caller's session before creating a child span."""
    if update_span is not None:
        try:
            from opentelemetry import context, trace  # type: ignore[import]

            parent = (
                getattr(trace.get_current_span(), "attributes", None) or {}
            )
            return str(
                context.get_value("session.id")
                or parent.get("traceroot.trace.session_id")
                or parent.get("session.id")
                or _inherited_session.get()
                or default
            )
        except ImportError:
            pass
    return default


@contextmanager
def use_session(session: str) -> Iterator[None]:
    """Carry the resolved session into child spans and nested agents."""
    if update_span is None:
        yield
        return
    token = _inherited_session.set(session)
    try:
        yield
    finally:
        _inherited_session.reset(token)


def capture_context() -> Context:
    """Capture the caller before a lazy response is consumed."""
    from opentelemetry import context  # type: ignore[import]

    return context.get_current()


@contextmanager
def use_context(caller_context: Context) -> Iterator[None]:
    """Restore the caller's OpenTelemetry context for one operation."""
    from opentelemetry import context  # type: ignore[import]

    token = context.attach(caller_context)
    try:
        yield
    finally:
        context.detach(token)


def context_attributes() -> dict[str, Any]:
    """Copy the same caller attributes as the SDK's observe decorator."""
    try:
        from openinference.instrumentation import (  # type: ignore[import]
            get_attributes_from_context,
        )

        return dict(get_attributes_from_context())
    except Exception:
        logger.debug("Unable to read traceroot context", exc_info=True)
        return {}


_active: ContextVar[Optional[ModelTrace]] = ContextVar(
    "camel_model_trace", default=None
)
_lock = Lock()
_provider = None


def _observe_provider(provider: Any) -> None:
    """Listen once per provider, without changing its exporter or sampler."""
    global _provider
    if _provider is provider:
        return
    with _lock:
        if _provider is provider:
            return

        from opentelemetry.sdk.trace import (  # type: ignore[import]
            SpanProcessor,
        )

        class NativeSpans(SpanProcessor):
            def on_start(self, span, parent_context=None):
                request = _active.get()
                if request is None:
                    return
                attrs = span.attributes or {}
                if (
                    attrs.get("openinference.span.kind") == "LLM"
                    or attrs.get("traceroot.span.type") == "llm"
                ):
                    request.captured = True

            # Bedrock sets its LLM attributes after starting the span.
            on_end = on_start

        provider.add_span_processor(NativeSpans())
        _provider = provider


class ModelTrace:
    """Fill a missing model span only after checking actual SDK coverage."""

    def __init__(self, model: str, messages: Any):
        self.model = model
        self.messages = messages
        self.start = time_ns()
        self._context = capture_context()
        self._attributes = context_attributes()
        self.captured = False
        self._tool_calls: dict[tuple[int, int], list[dict[str, Any]]] = {}

    def collect_tool_calls(self, chunk: ChatCompletionChunk) -> None:
        """Join streamed tool call fragments by choice and tool index."""
        for choice in chunk.choices:
            for delta in getattr(choice.delta, "tool_calls", None) or ():
                calls = self._tool_calls.setdefault(
                    (choice.index, delta.index), []
                )
                # A new ID can reuse a tool slot on compatible backends.
                if not calls or (
                    delta.id and calls[-1]["id"] not in ("", delta.id)
                ):
                    calls.append(
                        {
                            "id": "",
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        },
                    )
                call = calls[-1]
                if delta.id:
                    call["id"] = delta.id
                if delta.function:
                    call["function"]["name"] += delta.function.name or ""
                    call["function"]["arguments"] += (
                        delta.function.arguments or ""
                    )

    @contextmanager
    def activate(self) -> Iterator[None]:
        # Lazy backends can make their request on the first stream chunk.
        with use_context(self._context):
            token = _active.set(self)
            try:
                yield
            except (StopIteration, StopAsyncIteration):
                raise
            except BaseException:
                self.finish(error=True)
                raise
            finally:
                _active.reset(token)

    def finish_structured(
        self,
        stream: Optional[
            Union[
                ChatCompletionStream[BaseModel],
                AsyncChatCompletionStream[BaseModel],
            ]
        ],
        *,
        error: bool = False,
    ) -> None:
        """Record the consumed response without advancing a closed stream."""
        if self.captured:
            return
        result = None
        if stream is not None:
            try:
                result = stream.current_completion_snapshot
            except AssertionError:
                # The stream can be closed before receiving its first chunk.
                pass
            except Exception:
                logger.debug(
                    "Unable to read structured model output", exc_info=True
                )
        self.finish(result, error=error)

    def finish(
        self,
        result: Any = None,
        *,
        output: Optional[str] = None,
        usage: Any = None,
        error: bool = False,
    ) -> None:
        if self.captured:
            return
        self.captured = True
        try:
            from opentelemetry import trace  # type: ignore[import]

            if result is not None:
                answers = [
                    choice.message.model_dump(
                        include={"content", "tool_calls"}, exclude_none=True
                    )
                    if choice.message.tool_calls
                    else choice.message.content
                    for choice in result.choices
                ]
                answer = answers[0] if len(answers) == 1 else answers
                output = (
                    answer
                    if isinstance(answer, str)
                    else json.dumps(answer, default=str)
                )
                if result.usage is not None:
                    try:
                        usage = safe_model_dump(result.usage)
                    except Exception:
                        logger.debug(
                            "Unable to serialize model usage", exc_info=True
                        )
            elif self._tool_calls:
                output = json.dumps(
                    {
                        "content": output,
                        "tool_calls": [
                            call
                            for index in sorted(self._tool_calls)
                            for call in self._tool_calls[index]
                        ],
                    }
                )

            with trace.get_tracer(__name__).start_as_current_span(
                self.model,
                context=self._context,
                start_time=self.start,
                attributes={**self._attributes, "traceroot.span.type": "llm"},
            ) as span:
                if error:
                    span.set_status(
                        trace.StatusCode.ERROR, "Model request failed"
                    )
                sdk.update_current_span(
                    model=self.model,
                    input=json.dumps(
                        self.messages, ensure_ascii=False, default=str
                    ),
                    output=output,
                    usage=usage,
                )
        except Exception:
            logger.warning("Failed to trace model request", exc_info=True)


class TracedChatCompletionStreamManager(
    ChatCompletionStreamManager[BaseModel]
):
    """Trace a structured request at the SDK context manager boundary."""

    def __init__(
        self,
        manager: ChatCompletionStreamManager[BaseModel],
        request: ModelTrace,
    ) -> None:
        self._manager = manager
        self._request = request
        self._stream: Optional[ChatCompletionStream[BaseModel]] = None

    def __enter__(self) -> ChatCompletionStream[BaseModel]:
        self._request.start = time_ns()
        with self._request.activate():
            self._stream = self._manager.__enter__()
        return self._stream

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> None:
        try:
            with self._request.activate():
                return self._manager.__exit__(exc_type, exc, exc_tb)
        finally:
            self._request.finish_structured(
                self._stream, error=exc_type not in (None, GeneratorExit)
            )


class TracedAsyncChatCompletionStreamManager(
    AsyncChatCompletionStreamManager[BaseModel]
):
    """Trace an async structured request at context manager entry and exit."""

    def __init__(
        self,
        manager: AsyncChatCompletionStreamManager[BaseModel],
        request: ModelTrace,
    ) -> None:
        self._manager = manager
        self._request = request
        self._stream: Optional[AsyncChatCompletionStream[BaseModel]] = None

    async def __aenter__(self) -> AsyncChatCompletionStream[BaseModel]:
        self._request.start = time_ns()
        with self._request.activate():
            self._stream = await self._manager.__aenter__()
        return self._stream

    async def __aexit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> None:
        try:
            with self._request.activate():
                return await self._manager.__aexit__(exc_type, exc, exc_tb)
        finally:
            self._request.finish_structured(
                self._stream, error=exc_type not in (None, GeneratorExit)
            )


def model_trace(model: Any, messages: Any) -> Optional[ModelTrace]:
    if not tracing_enabled():
        return None
    try:
        from opentelemetry import trace  # type: ignore[import]

        _observe_provider(trace.get_tracer_provider())
        return ModelTrace(str(model), messages)
    except ImportError:
        return None
    except Exception:
        logger.warning("Failed to initialize model tracing", exc_info=True)
        return None
