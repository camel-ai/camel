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
"""Optional traceroot integration for CAMEL agents and model requests."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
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
from camel.utils import observe as noop_observe
from camel.utils.commons import safe_model_dump

if TYPE_CHECKING:
    from opentelemetry.context import Context  # type: ignore[import]

logger = get_logger(__name__)

_observe = noop_observe
update_span: Optional[Callable[..., None]] = None
sdk: Any = None
if (
    os.getenv("TRACEROOT_ENABLED", "").lower() == "true"
    and os.getenv("LANGFUSE_ENABLED", "").lower() != "true"
):
    try:
        import traceroot as sdk  # type: ignore[import,no-redef]

        _observe, update_span = sdk.observe, sdk.update_current_span
    except (ImportError, AttributeError):
        logger.warning("traceroot requires a compatible traceroot SDK.")


def tracing_enabled() -> bool:
    """Check the client at call time, after any startup configuration."""
    if update_span is None:
        return False
    try:
        client = sdk.get_client()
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
