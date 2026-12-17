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
from threading import Lock
from time import time_ns
from typing import Any, Callable, Iterator, Optional

from camel.logger import get_logger
from camel.utils import observe as noop_observe

logger = get_logger(__name__)

observe = noop_observe
update_span: Optional[Callable[..., None]] = None
sdk: Any = None
if (
    os.getenv("TRACEROOT_ENABLED", "").lower() == "true"
    and os.getenv("LANGFUSE_ENABLED", "").lower() != "true"
):
    try:
        import traceroot as sdk  # type: ignore[import,no-redef]

        observe, update_span = sdk.observe, sdk.update_current_span
    except (ImportError, AttributeError):
        logger.warning("traceroot requires a compatible traceroot SDK.")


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
                or default
            )
        except ImportError:
            pass
    return default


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
        self.captured = False

    @contextmanager
    def activate(self) -> Iterator[None]:
        # Lazy backends can make their request on the first stream chunk.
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
                usage = result.usage.model_dump() if result.usage else None

            with trace.get_tracer(__name__).start_as_current_span(
                self.model,
                start_time=self.start,
                attributes={"traceroot.span.type": "llm"},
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


def model_trace(model: Any, messages: Any) -> Optional[ModelTrace]:
    if update_span is None:
        return None
    try:
        from opentelemetry import trace  # type: ignore[import]

        if not trace.get_current_span().is_recording():
            return None
        _observe_provider(trace.get_tracer_provider())
        return ModelTrace(str(model), messages)
    except ImportError:
        return None
    except Exception:
        logger.warning("Failed to initialize model tracing", exc_info=True)
        return None
