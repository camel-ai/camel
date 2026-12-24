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
"""AGENT-HOOKS-0.1 host adapter for CAMEL ``ChatAgent``.

This module integrates the framework-neutral
`agent-hooks <https://github.com/responsibleai/agent-hooks>`_ control contract
into :class:`camel.agents.ChatAgent` as an optional, fail-closed governance
layer covering all eight interception points:

- ``agent_startup`` / ``input`` / ``output`` / ``agent_shutdown`` at step
  boundaries,
- ``pre_model_call`` / ``post_model_call`` around model backend calls,
- ``pre_tool_call`` / ``post_tool_call`` around internal tool execution.

The ``agent-hooks-sdk`` package is an optional dependency installed via
``pip install "camel-ai[agent-hooks]"``. Importing this module without the SDK
succeeds; calling a factory raises a descriptive ``ModuleNotFoundError``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import json
import os
import threading
import time
import uuid
from collections.abc import (
    AsyncIterable,
    Callable,
    Coroutine,
    Iterable,
    Mapping,
    Sequence,
)
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, cast

from openai.types.chat import ChatCompletionMessage
from openai.types.chat.chat_completion import Choice
from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall,
)
from openai.types.completion_usage import CompletionUsage
from pydantic import BaseModel

from camel.agents._types import ModelResponse, ToolCallRequest
from camel.logger import get_logger
from camel.messages import BaseMessage
from camel.types import ChatCompletion, RoleType
from camel.utils.tool_result import ToolResult

if TYPE_CHECKING:
    from agent_hooks import (
        AgentContextBuilder,
        ApprovalResolver,
        BindingContext,
        CompositionConfig,
        EnforcementMode,
        HostDeclaration,
        HostRegistry,
        HostSurface,
        IdentityProvider,
        InterceptionBlocked,
        InterceptionEmitter,
        InterceptionRecord,
        Interceptor,
    )

logger = get_logger(__name__)

_T = TypeVar("_T")

_FRAMEWORK_NAME = "camel-ai"
_HOST_ERROR_PREFIX = "host_error:"
_JCS_SHA256 = "jcs-sha256"
_DEFAULT_TIMEOUT = 5.0
_DEFAULT_MAX_RECORDS = 1024
_DEFAULT_MAX_STREAM_CHUNKS = 8192
_DEFAULT_MAX_STREAM_CHARS = 4_000_000
_MAX_CONCURRENT_BRIDGES = 64
_BRIDGE_JOIN_TIMEOUT = 5.0
_BRIDGE_TIMEOUT_GRACE = 2.0
_SHUTDOWN_TIMEOUT = 5.0
_BRIDGE_SEMAPHORE = threading.BoundedSemaphore(_MAX_CONCURRENT_BRIDGES)

#: Binding kind registered for CAMEL host declarations (spec §7.7).
CAMEL_INTERCEPTOR_KIND = "camel.interceptor"

#: Capabilities advertised by the CAMEL host surface.
CAMEL_HOST_SURFACE_CAPABILITIES: tuple[str, ...] = (
    "model_calls",
    "tool_calls",
    "int64_json",
    "bigint_json",
    "host_declaration",
)

#: Model-facing placeholder returned when policy denies ``pre_tool_call``.
BLOCKED_TOOL_CALL_MESSAGE = "[Tool call blocked by governance policy.]"

#: Model-facing placeholder returned when policy denies ``post_tool_call``.
BLOCKED_TOOL_RESULT_MESSAGE = "[Tool result blocked by governance policy.]"

_RESERVED_CONTEXT_KEYS = frozenset(
    {
        "spec",
        "interception_point",
        "timestamp",
        "sequence",
        "agent",
        "session",
        "target",
        "agent_init",
        "input",
        "model",
        "messages",
        "tools",
        "request_id",
        "response",
        "usage",
        "tool_call",
        "tool_result",
        "output",
        "summary",
    }
)

_SDK_MISSING_MESSAGE = (
    "The CAMEL agent-hooks integration requires the optional "
    "`agent-hooks-sdk` package. Install it with "
    '`pip install "camel-ai[agent-hooks]"` or '
    "`pip install agent-hooks-sdk`."
)

_DECLARATION_SDK_MISSING_MESSAGE = (
    "Loading an agent-hooks host declaration requires `agent-hooks-sdk` "
    "0.1.0b3 or later. Upgrade it with "
    "`pip install --upgrade agent-hooks-sdk`."
)


class AgentHooksWriteBackError(RuntimeError):
    """Raised when a ``transform`` verdict cannot be applied safely.

    This error is never swallowed by the adapter so malformed transforms
    always fail the step closed rather than running untransformed values.
    """


def _require_sdk() -> None:
    """Verify that ``agent-hooks-sdk`` is importable."""
    try:
        from agent_hooks import (
            AgentContextBuilder,
            EnforcementMode,
            InterceptionBlocked,
            InterceptionEmitter,
        )
    except ModuleNotFoundError as exc:
        if exc.name == "agent_hooks" or (exc.name or "").startswith(
            "agent_hooks."
        ):
            raise ModuleNotFoundError(_SDK_MISSING_MESSAGE) from exc
        raise
    else:
        del (
            AgentContextBuilder,
            EnforcementMode,
            InterceptionBlocked,
            InterceptionEmitter,
        )


def _require_declaration_sdk() -> None:
    """Verify that the installed ``agent-hooks-sdk`` includes declarations."""
    _require_sdk()
    try:
        from agent_hooks import HostDeclaration, HostRegistry, HostSurface
    except ImportError as exc:
        raise ImportError(_DECLARATION_SDK_MISSING_MESSAGE) from exc
    else:
        del HostDeclaration, HostRegistry, HostSurface


def _validate_l2_fields(
    l2_fields: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Validate optional L2 metadata fields against reserved envelope keys."""
    if not l2_fields:
        return {}
    validated: dict[str, Any] = {}
    for key, value in l2_fields.items():
        if not isinstance(key, str) or not key:
            raise ValueError("l2_fields keys must be non-empty strings.")
        if key in _RESERVED_CONTEXT_KEYS:
            raise ValueError(
                f"l2_fields may not overwrite reserved context key {key!r}."
            )
        if value is not None:
            validated[key] = _make_json_safe(value)
    return validated


def _validate_max_records(max_records: int | None) -> int | None:
    """Validate the bounded audit-record retention limit."""
    if max_records is None:
        return None
    if isinstance(max_records, bool) or max_records <= 0:
        raise ValueError("max_records must be a positive integer or None.")
    return max_records


def _validate_positive_int(value: int, *, name: str) -> int:
    """Validate a strictly positive integer bound."""
    if isinstance(value, bool) or value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value


def _validate_identity_provider(
    identity_provider: str | IdentityProvider | None,
) -> str | IdentityProvider | None:
    """Eagerly validate ``identity_provider`` before session startup."""
    if identity_provider is None or identity_provider == _JCS_SHA256:
        return identity_provider
    from agent_hooks import IdentityProvider as _IdProvider

    if isinstance(identity_provider, _IdProvider):
        return identity_provider
    raise ValueError(
        "identity_provider must be 'jcs-sha256', an IdentityProvider "
        f"instance, or None; got {identity_provider!r}."
    )


def _validate_registry_surface(registry: HostRegistry) -> None:
    """Ensure a caller-supplied ``HostRegistry`` does not advertise points,
    capabilities, or postures that CAMEL does not implement."""
    expected = _build_camel_host_surface()
    actual = getattr(registry, "surface", None)
    if actual is None:
        return
    extra_points = actual.interception_points - expected.interception_points
    if extra_points:
        raise ValueError(
            "Caller registry advertises interception points CAMEL does not "
            f"emit: {sorted(p.value for p in extra_points)}."
        )
    extra_caps = actual.capabilities - expected.capabilities
    if extra_caps:
        raise ValueError(
            "Caller registry advertises capabilities CAMEL does not "
            f"implement: {sorted(extra_caps)}."
        )
    if actual.tool_seam_host_error != expected.tool_seam_host_error:
        raise ValueError(
            "Caller registry surface tool_seam_host_error must be "
            f"{expected.tool_seam_host_error!r}, got "
            f"{actual.tool_seam_host_error!r}."
        )
    if actual.streams_unbuffered:
        raise ValueError(
            "Caller registry surface cannot set streams_unbuffered=True; "
            "CAMEL buffers governed streams fail-closed."
        )


def _validate_timeout(timeout: float | None) -> float | None:
    """Validate per-interceptor timeout configuration."""
    if timeout is None:
        return None
    if isinstance(timeout, bool) or timeout <= 0:
        raise ValueError("timeout must be a positive number or None.")
    return float(timeout)


class _AsyncInterceptor(Protocol):
    """Protocol for async Agent Hooks interceptors awaited by the emitter."""

    def intercept(
        self, ctx: dict[str, Any], /
    ) -> Coroutine[Any, Any, Any]: ...


@dataclass(frozen=True)
class InterceptorBinding:
    """Explicit registration binding for an Agent Hooks interceptor.

    Use ``at`` to scope an interceptor (for example, an
    ``agent-control-spec`` ``AcsInterceptor``) to specific interception
    points while leaving other points to separate interceptors.
    """

    interceptor: Interceptor | _AsyncInterceptor
    name: str | None = None
    at: tuple[str, ...] | None = None


def _implemented_interception_points() -> frozenset[Any]:
    """Return the exact eight ``InterceptionPoint`` members CAMEL emits."""
    from agent_hooks import InterceptionPoint

    return frozenset(
        {
            InterceptionPoint.AGENT_STARTUP,
            InterceptionPoint.INPUT,
            InterceptionPoint.PRE_MODEL_CALL,
            InterceptionPoint.POST_MODEL_CALL,
            InterceptionPoint.PRE_TOOL_CALL,
            InterceptionPoint.POST_TOOL_CALL,
            InterceptionPoint.OUTPUT,
            InterceptionPoint.AGENT_SHUTDOWN,
        }
    )


def _normalize_interceptors(
    interceptors: Sequence[
        Interceptor
        | _AsyncInterceptor
        | tuple[str | None, Interceptor | _AsyncInterceptor]
        | InterceptorBinding
    ],
) -> tuple[InterceptorBinding, ...]:
    """Normalize interceptor entries into :class:`InterceptorBinding` items."""
    from agent_hooks import InterceptionPoint

    valid_points = {pt.value for pt in _implemented_interception_points()}
    normalized: list[InterceptorBinding] = []
    for item in interceptors:
        if isinstance(item, InterceptorBinding):
            if item.name is not None and not isinstance(item.name, str):
                raise TypeError("Interceptor registration name must be str.")
            points: tuple[str, ...] | None = None
            if item.at is not None:
                raw_points = tuple(
                    getattr(p, "value", str(p)) for p in item.at
                )
                if not raw_points:
                    raise ValueError(
                        "InterceptorBinding.at must contain at least one "
                        "interception point or be None."
                    )
                for pt in raw_points:
                    if pt not in valid_points:
                        try:
                            InterceptionPoint(pt)
                        except ValueError as exc:
                            raise ValueError(
                                f"Unknown interception point {pt!r}."
                            ) from exc
                        raise ValueError(
                            f"Unsupported interception point {pt!r} for "
                            "CAMEL host surface."
                        )
                points = raw_points
            normalized.append(
                InterceptorBinding(
                    interceptor=item.interceptor,
                    name=item.name,
                    at=points,
                )
            )
        elif isinstance(item, tuple) and len(item) == 2:
            name, interceptor = item
            if name is not None and not isinstance(name, str):
                raise TypeError("Interceptor registration name must be str.")
            normalized.append(
                InterceptorBinding(interceptor=interceptor, name=name)
            )
        else:
            normalized.append(
                InterceptorBinding(interceptor=cast("Interceptor", item))
            )
    return tuple(normalized)


def _build_camel_host_surface() -> HostSurface:
    """Build the ``HostSurface`` declaring CAMEL's eight hook points."""
    from agent_hooks import HostSurface

    return HostSurface(
        interception_points=_implemented_interception_points(),
        capabilities=frozenset(CAMEL_HOST_SURFACE_CAPABILITIES),
        tool_seam_host_error="terminate",
        streams_unbuffered=False,
    )


def _build_camel_registry(
    interceptors: Mapping[str, Interceptor | _AsyncInterceptor] | None = None,
    base_registry: HostRegistry | None = None,
) -> HostRegistry:
    """Create or augment a ``HostRegistry`` with ``camel.interceptor``."""
    from agent_hooks import HostRegistry

    if base_registry is not None:
        _validate_registry_surface(base_registry)
        registry = base_registry
    else:
        registry = HostRegistry(surface=_build_camel_host_surface())
    if interceptors is not None:
        lookup = dict(interceptors)

        def _resolve_camel_interceptor(
            config: Any, ctx: BindingContext
        ) -> Interceptor:
            if config is None:
                name = ctx.id
            elif isinstance(config, Mapping):
                raw_name = config.get("name", ctx.id)
                if not isinstance(raw_name, str) or not raw_name:
                    raise ValueError(
                        f"Binding {ctx.id!r} config.name must be a non-empty "
                        "string."
                    )
                name = raw_name
            else:
                raise ValueError(
                    f"Binding {ctx.id!r} config must be a mapping or null."
                )
            if name not in lookup:
                raise ValueError(
                    f"No CAMEL interceptor supplied for binding {ctx.id!r} "
                    f"(looked up name {name!r})."
                )
            return cast("Interceptor", lookup[name])

        registry.kind(CAMEL_INTERCEPTOR_KIND, _resolve_camel_interceptor)
    return registry


@dataclass(frozen=True)
class AgentHooksConfig:
    """Immutable configuration attaching Agent Hooks governance to a
    :class:`~camel.agents.ChatAgent`.

    Construct via :func:`create_agent_hooks_config`,
    :func:`create_agent_hooks_config_from_emitter`, or
    :func:`create_agent_hooks_config_from_declaration`.
    """

    interceptors: tuple[InterceptorBinding, ...] = ()
    resolver: ApprovalResolver | None = None
    mode: EnforcementMode | None = None
    composition: CompositionConfig | None = None
    identity_provider: str | IdentityProvider | None = _JCS_SHA256
    timeout: float | None = _DEFAULT_TIMEOUT
    max_records: int | None = _DEFAULT_MAX_RECORDS
    record_sink: Callable[[InterceptionRecord], None] | None = None
    l2_fields: tuple[tuple[str, Any], ...] = ()
    max_stream_chunks: int = _DEFAULT_MAX_STREAM_CHUNKS
    max_stream_chars: int = _DEFAULT_MAX_STREAM_CHARS
    emitter: InterceptionEmitter | None = None
    builder: AgentContextBuilder | None = None
    declaration: HostDeclaration | None = None
    registry: HostRegistry | None = None

    def __post_init__(self) -> None:
        has_emitter = self.emitter is not None or self.builder is not None
        has_decl = self.declaration is not None or self.registry is not None
        if has_emitter and (self.emitter is None or self.builder is None):
            raise ValueError(
                "Host-owned AgentHooksConfig requires both emitter and "
                "builder."
            )
        if has_decl and (self.declaration is None or self.registry is None):
            raise ValueError(
                "Declaration AgentHooksConfig requires both declaration and "
                "registry."
            )
        if has_emitter and has_decl:
            raise ValueError(
                "AgentHooksConfig cannot combine emitter/builder with a host "
                "declaration."
            )
        if (has_emitter or has_decl) and self.interceptors:
            raise ValueError(
                "AgentHooksConfig cannot combine interceptors with an "
                "explicit emitter or host declaration."
            )
        _validate_timeout(self.timeout)
        _validate_max_records(self.max_records)
        _validate_positive_int(
            self.max_stream_chunks, name="max_stream_chunks"
        )
        _validate_positive_int(self.max_stream_chars, name="max_stream_chars")
        if self.l2_fields:
            _validate_l2_fields(dict(self.l2_fields))

    @property
    def is_host_owned(self) -> bool:
        """Whether this config wraps a caller-owned emitter and builder."""
        return self.emitter is not None and self.builder is not None


def create_agent_hooks_config(
    interceptors: Sequence[
        Interceptor
        | _AsyncInterceptor
        | tuple[str | None, Interceptor | _AsyncInterceptor]
        | InterceptorBinding
    ],
    *,
    resolver: ApprovalResolver | None = None,
    mode: EnforcementMode | None = None,
    composition: CompositionConfig | None = None,
    identity_provider: str | IdentityProvider | None = _JCS_SHA256,
    timeout: float | None = _DEFAULT_TIMEOUT,
    max_records: int | None = _DEFAULT_MAX_RECORDS,
    record_sink: Callable[[InterceptionRecord], None] | None = None,
    l2_fields: Mapping[str, Any] | None = None,
    max_stream_chunks: int = _DEFAULT_MAX_STREAM_CHUNKS,
    max_stream_chars: int = _DEFAULT_MAX_STREAM_CHARS,
) -> AgentHooksConfig:
    """Create a step-scoped Agent Hooks configuration for ``ChatAgent``.

    Each ``ChatAgent.step()`` / ``ChatAgent.astep()`` call creates a fresh
    ``InterceptionEmitter`` and ``AgentContextBuilder`` bracketed by
    ``agent_startup`` and ``agent_shutdown``.

    Args:
        interceptors: Interceptors (or ``(name, interceptor)`` tuples) to
            register in order on each step's emitter.
        resolver: Optional approval resolver for ``deny`` verdicts carrying
            an ``approval`` block (spec §9).
        mode: Enforcement mode (defaults to ``EnforcementMode.ENFORCE``).
        composition: Optional composition profile configuration (spec §7.1).
        identity_provider: Identity provider name (``"jcs-sha256"``),
            custom ``IdentityProvider``, or ``None`` (spec §10.1).
        timeout: Per-interceptor / resolver timeout in seconds (default 5.0).
        max_records: Maximum records retained in memory per step (default
            1024; pass ``None`` for unbounded retention).
        record_sink: Optional callback receiving every ``InterceptionRecord``
            as it is finalized.
        l2_fields: Optional trusted L2 metadata (e.g. ``tenant``, ``trace``,
            ``actor``) stamped onto every emitted context.

    Returns:
        An immutable :class:`AgentHooksConfig` to pass to
        ``ChatAgent(..., agent_hooks=config)``.
    """
    _require_sdk()
    validated_l2 = _validate_l2_fields(l2_fields)
    validated_id = _validate_identity_provider(identity_provider)
    return AgentHooksConfig(
        interceptors=_normalize_interceptors(interceptors),
        resolver=resolver,
        mode=mode,
        composition=composition,
        identity_provider=validated_id,
        timeout=_validate_timeout(timeout),
        max_records=_validate_max_records(max_records),
        record_sink=record_sink,
        l2_fields=tuple(validated_l2.items()),
        max_stream_chunks=_validate_positive_int(
            max_stream_chunks, name="max_stream_chunks"
        ),
        max_stream_chars=_validate_positive_int(
            max_stream_chars, name="max_stream_chars"
        ),
    )


def create_agent_hooks_config_from_emitter(
    emitter: InterceptionEmitter,
    builder: AgentContextBuilder,
    *,
    max_stream_chunks: int = _DEFAULT_MAX_STREAM_CHUNKS,
    max_stream_chars: int = _DEFAULT_MAX_STREAM_CHARS,
) -> AgentHooksConfig:
    """Attach a host-owned ``InterceptionEmitter`` and ``AgentContextBuilder``.

    Use this factory when the caller manages the outer session lifecycle
    across multiple ``ChatAgent`` steps. The adapter emits only per-step
    points (``input``, ``pre_model_call``, ``post_model_call``,
    ``pre_tool_call``, ``post_tool_call``, ``output``) and leaves
    ``agent_startup`` / ``agent_shutdown`` to the host.

    Note: ``InterceptionEmitter`` is single-event-loop-affine (spec §12.2).
    Prefer ``ChatAgent.astep()`` when registering async interceptors that hold
    loop-bound clients, because each synchronous ``ChatAgent.step()`` runs on
    its own private event loop thread.
    """
    _require_sdk()
    if emitter is None or builder is None:
        raise ValueError("Both emitter and builder are required.")
    return AgentHooksConfig(
        emitter=emitter,
        builder=builder,
        timeout=None,
        max_records=None,
        max_stream_chunks=_validate_positive_int(
            max_stream_chunks, name="max_stream_chunks"
        ),
        max_stream_chars=_validate_positive_int(
            max_stream_chars, name="max_stream_chars"
        ),
    )


def create_agent_hooks_config_from_declaration(
    declaration: HostDeclaration | Mapping[str, Any] | str | os.PathLike[str],
    *,
    interceptors: Mapping[str, Interceptor | _AsyncInterceptor] | None = None,
    registry: HostRegistry | None = None,
    record_sink: Callable[[InterceptionRecord], None] | None = None,
    l2_fields: Mapping[str, Any] | None = None,
    max_stream_chunks: int = _DEFAULT_MAX_STREAM_CHUNKS,
    max_stream_chars: int = _DEFAULT_MAX_STREAM_CHARS,
) -> AgentHooksConfig:
    """Create a step-scoped config backed by an Agent Hooks host declaration.

    Accepts a :class:`~agent_hooks.HostDeclaration`, parsed JSON mapping,
    JSON string, or path to a declaration JSON file (spec §7.7). Validates
    the declaration eagerly against CAMEL's :class:`~agent_hooks.HostSurface`
    via ``registry.resolve(...)`` without double-invoking kind resolvers.
    Note that each ``ChatAgent`` step builds a fresh emitter via the
    registered kind resolvers, so custom resolvers should be repeatable
    factories.
    """
    _require_declaration_sdk()
    from agent_hooks import HostDeclaration, InterceptionEmitter

    resolved_decl: HostDeclaration
    if isinstance(declaration, HostDeclaration):
        resolved_decl = declaration
    elif isinstance(declaration, os.PathLike):
        resolved_decl = HostDeclaration.from_path(declaration)
    elif isinstance(declaration, str):
        stripped = declaration.lstrip()
        if stripped.startswith("{"):
            resolved_decl = HostDeclaration.from_json(declaration)
        else:
            resolved_decl = HostDeclaration.from_path(declaration)
    elif isinstance(declaration, Mapping):
        resolved_decl = HostDeclaration.from_value(dict(declaration))
    else:
        raise TypeError(
            "declaration must be a HostDeclaration, mapping, JSON string, "
            "or filesystem path."
        )

    resolved_registry = _build_camel_registry(
        interceptors=interceptors, base_registry=registry
    )
    # Validate schema, surface, and step-11 binding resolution eagerly at
    # load time per spec §7.7.9 (e.g. AH-CTK-138 binding_rejected).
    InterceptionEmitter.from_declaration(resolved_decl, resolved_registry)

    validated_l2 = _validate_l2_fields(l2_fields)
    return AgentHooksConfig(
        declaration=resolved_decl,
        registry=resolved_registry,
        timeout=None,
        max_records=None,
        record_sink=record_sink,
        l2_fields=tuple(validated_l2.items()),
        max_stream_chunks=_validate_positive_int(
            max_stream_chunks, name="max_stream_chunks"
        ),
        max_stream_chars=_validate_positive_int(
            max_stream_chars, name="max_stream_chars"
        ),
    )


# ---------------------------------------------------------------------------
# Bounded sync-to-async execution bridge (for sync ChatAgent.step())
# ---------------------------------------------------------------------------


class _SyncAsyncBridge:
    """Dedicated single-thread event loop for one synchronous ``step()``.

    ``InterceptionEmitter`` is single-event-loop-affine (spec §12.2). Running
    every emission for one sync step on one private loop thread avoids
    ``asyncio.run()`` failures inside already-running loops (e.g. FastAPI,
    Jupyter) while keeping sequence assignment atomic and thread usage
    strictly bounded to one thread per active sync step.
    """

    __slots__ = (
        "_closed",
        "_lock",
        "_loop",
        "_poisoned",
        "_ready",
        "_thread",
    )

    def __init__(self) -> None:
        if not _BRIDGE_SEMAPHORE.acquire(timeout=_BRIDGE_JOIN_TIMEOUT):
            raise RuntimeError(
                "CAMEL agent-hooks concurrent sync bridge limit "
                f"({_MAX_CONCURRENT_BRIDGES}) exceeded."
            )
        self._lock = threading.Lock()
        self._closed = False
        self._poisoned = False
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = threading.Thread(
            target=self._run_loop,
            name="camel-agent-hooks-loop",
            daemon=True,
        )
        try:
            self._thread.start()
        except BaseException:
            _BRIDGE_SEMAPHORE.release()
            raise
        if not self._ready.wait(timeout=_BRIDGE_JOIN_TIMEOUT):
            with self._lock:
                self._closed = True
                self._poisoned = True
            raise RuntimeError(
                "Timed out starting CAMEL agent-hooks event loop thread."
            )

    @property
    def poisoned(self) -> bool:
        with self._lock:
            return self._poisoned

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            with self._lock:
                if self._closed:
                    return
                self._loop = loop
            self._ready.set()
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                logger.debug(
                    "Error while draining agent-hooks private event loop.",
                    exc_info=True,
                )
            finally:
                asyncio.set_event_loop(None)
                loop.close()
                _BRIDGE_SEMAPHORE.release()

    def run(
        self, coro: Coroutine[Any, Any, _T], *, timeout: float | None = None
    ) -> _T:
        """Execute ``coro`` on the private loop with bounded cancellation."""
        done_evt = threading.Event()

        async def _tracked() -> _T:
            try:
                return await coro
            finally:
                done_evt.set()

        with self._lock:
            if self._closed or self._poisoned or self._loop is None:
                coro.close()
                raise RuntimeError("AgentHooks sync bridge is closed.")
            future: concurrent.futures.Future[_T] = (
                asyncio.run_coroutine_threadsafe(_tracked(), self._loop)
            )
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            if not done_evt.wait(timeout=0.5):
                with self._lock:
                    self._poisoned = True
            raise
        except BaseException:
            future.cancel()
            if not done_evt.wait(timeout=0.5):
                with self._lock:
                    self._poisoned = True
            raise

    def close(self) -> None:
        """Cancel pending work, stop the loop, and join the worker thread."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            poisoned = self._poisoned
            loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if self._thread.is_alive():
            join_wait = 0.5 if poisoned else _BRIDGE_JOIN_TIMEOUT
            self._thread.join(timeout=join_wait)
            if self._thread.is_alive():
                logger.warning(
                    "CAMEL agent-hooks worker thread did not exit within "
                    "%.1fs.",
                    join_wait,
                )


# ---------------------------------------------------------------------------
# Wire projection & fail-closed write-back codecs
# ---------------------------------------------------------------------------


def _wire_equal(left: Any, right: Any) -> bool:
    """Type-aware equality for wire JSON values (distinguishes bool vs int)."""
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if left.keys() != right.keys():
            return False
        return all(_wire_equal(left[k], right[k]) for k in left)
    left_seq = isinstance(left, Sequence) and not isinstance(
        left, (str, bytes, bytearray)
    )
    right_seq = isinstance(right, Sequence) and not isinstance(
        right, (str, bytes, bytearray)
    )
    if left_seq and right_seq:
        if len(left) != len(right):
            return False
        return all(_wire_equal(a, b) for a, b in zip(left, right))
    return bool(left == right)


def _make_json_safe(value: Any, *, _depth: int = 0) -> Any:
    """Project Python/CAMEL objects to JSON-compatible wire values.

    Preserves ``int`` and ``float`` values verbatim so the ``agent-hooks``
    core enforces spec §4.4 numeric bounds (rejecting non-finite floats and
    out-of-domain integers fail-closed with ``host_error:context_invalid``).
    """
    if _depth > 32:
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return _make_json_safe(value.value, _depth=_depth + 1)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, ToolResult):
        if value.images:
            return {
                "text": value.text,
                "images": list(value.images),
            }
        return value.text
    if isinstance(value, BaseModel):
        return _make_json_safe(
            value.model_dump(mode="python"), _depth=_depth + 1
        )
    if isinstance(value, Mapping):
        return {
            str(k): _make_json_safe(v, _depth=_depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_make_json_safe(item, _depth=_depth + 1) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [_make_json_safe(item, _depth=_depth + 1) for item in value]
        return sorted(
            items,
            key=lambda x: json.dumps(x, sort_keys=True, default=str),
        )
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _input_role_str(message: BaseMessage) -> str:
    """Map a CAMEL ``BaseMessage`` role onto spec input role enum."""
    role = getattr(message.role_type, "value", str(message.role_type)).lower()
    if role in ("user", "system"):
        return role
    return "external"


def _project_input_content(message: BaseMessage) -> Any:
    """Project a CAMEL ``BaseMessage`` input payload including media flags."""
    has_images = bool(message.image_list)
    has_video = bool(message.video_bytes)
    if has_images or has_video:
        payload: dict[str, Any] = {"text": message.content}
        if has_images and message.image_list is not None:
            payload["image_count"] = len(message.image_list)
        if has_video and message.video_bytes is not None:
            payload["video_bytes_len"] = len(message.video_bytes)
        return payload
    return message.content


def _apply_input_transform(
    original: BaseMessage, before_content: Any, after: Any
) -> BaseMessage:
    """Apply a transformed ``input`` target onto a fresh ``BaseMessage``.

    When a transform replaces a multimodal payload with a plain string or
    ``None``, original ``image_list`` and ``video_bytes`` are stripped so
    unapproved media cannot bypass input redaction.
    """
    if not isinstance(after, Mapping) or "content" not in after:
        raise AgentHooksWriteBackError(
            "agent-hooks input transform must produce a mapping with "
            "'content'."
        )
    after_content = after["content"]
    if _wire_equal(after_content, before_content):
        return original
    strip_images = False
    strip_video = False
    if after_content is None:
        new_content = ""
        strip_images = True
        strip_video = True
    elif isinstance(after_content, str):
        new_content = after_content
        strip_images = True
        strip_video = True
    elif isinstance(after_content, Mapping) and isinstance(
        after_content.get("text"), str
    ):
        new_content = cast(str, after_content["text"])
        if not after_content.get("image_count"):
            strip_images = True
        if not after_content.get("video_bytes_len"):
            strip_video = True
    else:
        raise AgentHooksWriteBackError(
            "agent-hooks input transform produced an unsupported content type."
        )
    rebuilt = original.create_new_instance(new_content)
    if strip_images:
        rebuilt.image_list = None
    if strip_video:
        rebuilt.video_bytes = None
    return rebuilt


def _project_openai_messages(
    messages: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Project OpenAI-format messages to wire JSON without flattening media."""
    projected: list[dict[str, Any]] = []
    for msg in messages:
        wire_msg = cast(dict[str, Any], _make_json_safe(dict(msg)))
        if "role" not in wire_msg:
            wire_msg["role"] = "user"
        if "content" not in wire_msg:
            wire_msg["content"] = ""
        projected.append(wire_msg)
    return projected


def _apply_pre_model_transform(
    originals: Sequence[Any],
    before: Sequence[Mapping[str, Any]],
    after: Any,
) -> list[Any]:
    """Convert transformed ``pre_model_call`` messages back to OpenAI dicts."""
    if not isinstance(after, list):
        raise AgentHooksWriteBackError(
            "agent-hooks pre_model_call transform must produce a list of "
            "messages."
        )
    validated: list[dict[str, Any]] = []
    for item in after:
        if not isinstance(item, Mapping) or "role" not in item:
            raise AgentHooksWriteBackError(
                "agent-hooks pre_model_call transform produced a message "
                "without 'role'."
            )
        if "content" not in item and "tool_calls" not in item:
            raise AgentHooksWriteBackError(
                "agent-hooks pre_model_call transform produced a message "
                "without 'content' or 'tool_calls'."
            )
        validated.append(dict(item))
    if _wire_equal(validated, list(before)):
        return list(originals)
    return validated


def _project_tool_calls(
    tool_call_requests: Sequence[ToolCallRequest] | None,
) -> list[dict[str, Any]]:
    """Project CAMEL ``ToolCallRequest`` objects to spec wire tool_calls."""
    if not tool_call_requests:
        return []
    return [
        {
            "id": req.tool_call_id,
            "name": req.tool_name,
            "args": cast(dict[str, Any], _make_json_safe(req.args)),
        }
        for req in tool_call_requests
    ]


def _project_tool_declarations(
    tool_schemas: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]] | None:
    """Project OpenAI tool schemas onto AGENT-HOOKS-0.1 ``tool_decl`` objects
    (``{name, description?, schema?}`` per ``pre_model_call.schema.json``)."""
    if not tool_schemas:
        return None
    decls: list[dict[str, Any]] = []
    for raw in tool_schemas:
        raw_fn = raw.get("function")
        fn: Mapping[str, Any] = raw_fn if isinstance(raw_fn, Mapping) else raw
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            continue
        decl: dict[str, Any] = {"name": name}
        desc = fn.get("description")
        if isinstance(desc, str):
            decl["description"] = desc
        params = fn.get("parameters") or fn.get("schema")
        if isinstance(params, Mapping):
            decl["schema"] = cast(
                dict[str, Any], _make_json_safe(dict(params))
            )
        decls.append(decl)
    return decls or None


def _project_usage(
    usage_dict: Mapping[str, Any] | None,
) -> dict[str, int] | None:
    """Extract non-negative token counts per ``post_model_call.schema.json``
    (``prompt_tokens`` / ``completion_tokens``)."""
    if not usage_dict:
        return None
    out: dict[str, int] = {}
    prompt = usage_dict.get("prompt_tokens")
    completion = usage_dict.get("completion_tokens")
    if (
        isinstance(prompt, int)
        and not isinstance(prompt, bool)
        and prompt >= 0
    ):
        out["prompt_tokens"] = prompt
    if (
        isinstance(completion, int)
        and not isinstance(completion, bool)
        and completion >= 0
    ):
        out["completion_tokens"] = completion
    return out or None


def _project_model_response_content(response: ModelResponse) -> Any:
    """Project ``ModelResponse.output_messages`` content (including
    ``reasoning_content`` when present so reasoning traces are mediated)."""
    if not response.output_messages:
        return ""
    if len(response.output_messages) == 1:
        msg = response.output_messages[0]
        if msg.reasoning_content:
            return {
                "text": msg.content,
                "reasoning_content": msg.reasoning_content,
            }
        return msg.content
    projected: list[dict[str, Any]] = []
    for msg in response.output_messages:
        entry: dict[str, Any] = {"role": "assistant", "content": msg.content}
        if msg.reasoning_content:
            entry["reasoning_content"] = msg.reasoning_content
        projected.append(entry)
    return projected


def _apply_post_model_transform(
    response: ModelResponse,
    before_content: Any,
    before_tool_calls: list[dict[str, Any]],
    after: Any,
    *,
    role_name: str,
    role_type: RoleType,
) -> ModelResponse:
    """Write a transformed ``post_model_call`` response back safely."""
    if not isinstance(after, Mapping):
        raise AgentHooksWriteBackError(
            "agent-hooks post_model_call transform must produce a response "
            "mapping."
        )
    after_content = after.get("content", before_content)
    after_tool_calls = after.get("tool_calls", before_tool_calls)
    after_finish = after.get("finish_reason")
    before_finish = (
        response.finish_reasons[0] if response.finish_reasons else "stop"
    )

    content_changed = not _wire_equal(after_content, before_content)
    tools_changed = not _wire_equal(after_tool_calls, before_tool_calls)
    finish_changed = (
        isinstance(after_finish, str)
        and bool(after_finish)
        and after_finish != before_finish
    )
    if not content_changed and not tools_changed and not finish_changed:
        return response

    def _rebuilt_message(
        src: BaseMessage | None,
        text: str,
        *,
        reasoning: str | None = None,
    ) -> BaseMessage:
        if src is not None:
            msg = src.create_new_instance(text)
            # Clear stale structured/reasoning/logprobs fields so redactions
            # cannot leak original unredacted data through .parsed,
            # .reasoning_content, or meta_dict['logprobs_info'].
            msg.parsed = None
            msg.reasoning_content = reasoning
            if (
                isinstance(msg.meta_dict, dict)
                and "logprobs_info" in msg.meta_dict
            ):
                copied_meta = dict(msg.meta_dict)
                copied_meta.pop("logprobs_info", None)
                msg.meta_dict = copied_meta
            return msg
        return BaseMessage(
            role_name=role_name,
            role_type=role_type,
            meta_dict={},
            content=text,
            reasoning_content=reasoning,
        )

    new_messages = list(response.output_messages)
    if content_changed:
        if after_content is None:
            new_messages = []
        elif isinstance(after_content, str):
            first = new_messages[0] if new_messages else None
            # Single string replacement supersedes all choices so multi-choice
            # entries [1:] cannot retain unredacted content.
            new_messages = [_rebuilt_message(first, after_content)]
        elif isinstance(after_content, Mapping) and isinstance(
            after_content.get("text"), str
        ):
            first = new_messages[0] if new_messages else None
            raw_reasoning = after_content.get("reasoning_content")
            reasoning = (
                raw_reasoning if isinstance(raw_reasoning, str) else None
            )
            new_messages = [
                _rebuilt_message(
                    first,
                    cast(str, after_content["text"]),
                    reasoning=reasoning,
                )
            ]
        elif isinstance(after_content, list):
            rebuilt: list[BaseMessage] = []
            for idx, item in enumerate(after_content):
                item_reasoning: str | None = None
                if isinstance(item, str):
                    text = item
                elif isinstance(item, Mapping) and isinstance(
                    item.get("content"), str
                ):
                    text = cast(str, item["content"])
                    raw_r = item.get("reasoning_content")
                    if isinstance(raw_r, str):
                        item_reasoning = raw_r
                else:
                    raise AgentHooksWriteBackError(
                        "agent-hooks post_model_call transform produced an "
                        "unsupported message content item."
                    )
                src = new_messages[idx] if idx < len(new_messages) else None
                rebuilt.append(
                    _rebuilt_message(src, text, reasoning=item_reasoning)
                )
            new_messages = rebuilt
        else:
            raise AgentHooksWriteBackError(
                "agent-hooks post_model_call transform produced an "
                "unsupported content type."
            )

    new_tool_requests = response.tool_call_requests
    if tools_changed:
        if not isinstance(after_tool_calls, list):
            raise AgentHooksWriteBackError(
                "agent-hooks post_model_call transform 'tool_calls' must be "
                "a list."
            )
        existing_extra = {
            req.tool_call_id: req.extra_content
            for req in (response.tool_call_requests or [])
        }
        rebuilt_calls: list[ToolCallRequest] = []
        for item in after_tool_calls:
            if not isinstance(item, Mapping):
                raise AgentHooksWriteBackError(
                    "agent-hooks post_model_call transform tool_call must be "
                    "a mapping."
                )
            call_id = item.get("id")
            name = item.get("name")
            args = item.get("args")
            if (
                not isinstance(call_id, str)
                or not call_id
                or not isinstance(name, str)
                or not name
                or not isinstance(args, Mapping)
            ):
                raise AgentHooksWriteBackError(
                    "agent-hooks post_model_call transform tool_call must "
                    "have non-empty str 'id'/'name' and mapping 'args'."
                )
            rebuilt_calls.append(
                ToolCallRequest(
                    tool_name=name,
                    args=dict(args),
                    tool_call_id=call_id,
                    extra_content=existing_extra.get(call_id),
                )
            )
        new_tool_requests = rebuilt_calls or None

    new_finish_reasons = list(response.finish_reasons)
    if finish_changed:
        if new_finish_reasons:
            new_finish_reasons[0] = cast(str, after_finish)
        else:
            new_finish_reasons = [cast(str, after_finish)]

    return ModelResponse(
        response=response.response,
        tool_call_requests=new_tool_requests,
        output_messages=new_messages,
        finish_reasons=new_finish_reasons,
        usage_dict=dict(response.usage_dict),
        response_id=response.response_id,
    )


def _apply_pre_tool_transform(
    original_args: Mapping[str, Any],
    before_wire: Mapping[str, Any],
    after: Any,
) -> dict[str, Any]:
    """Merge transformed ``pre_tool_call`` arguments onto native args."""
    if not isinstance(after, Mapping):
        raise AgentHooksWriteBackError(
            "agent-hooks pre_tool_call transform must produce a mapping of "
            "arguments."
        )
    effective = {str(k): v for k, v in after.items()}
    if _wire_equal(effective, dict(before_wire)):
        return dict(original_args)
    merged = {k: v for k, v in original_args.items() if k in effective}
    for key, value in effective.items():
        if key not in before_wire or not _wire_equal(before_wire[key], value):
            merged[key] = value
    return merged


def _apply_post_tool_transform(
    original_result: Any, before_wire: Any, after: Any
) -> Any:
    """Apply a transformed ``post_tool_call`` value without leaking images."""
    if _wire_equal(after, before_wire):
        return original_result
    if isinstance(original_result, ToolResult):
        # Replacing the full target with a plain string drops original images
        # so redaction policies never leak unapproved image attachments.
        if isinstance(after, str):
            return ToolResult(text=after, images=[])
        if isinstance(after, Mapping) and isinstance(after.get("text"), str):
            if "images" in after:
                raw_images = after.get("images")
                images = (
                    list(raw_images) if isinstance(raw_images, list) else []
                )
            else:
                images = []
            return ToolResult(text=cast(str, after["text"]), images=images)
    return after


def _apply_output_transform(
    response: ModelResponse,
    before_content: Any,
    after: Any,
    *,
    role_name: str,
    role_type: RoleType,
) -> ModelResponse:
    """Apply a transformed ``output`` target before persisting final output."""
    if not isinstance(after, Mapping) or "content" not in after:
        raise AgentHooksWriteBackError(
            "agent-hooks output transform must produce a mapping with "
            "'content'."
        )
    after_content = after["content"]
    if _wire_equal(after_content, before_content):
        return response
    return _apply_post_model_transform(
        response,
        before_content,
        _project_tool_calls(response.tool_call_requests),
        {
            "content": after_content,
            "tool_calls": _project_tool_calls(response.tool_call_requests),
        },
        role_name=role_name,
        role_type=role_type,
    )


def _is_host_error_block(exc: InterceptionBlocked) -> bool:
    """Return True when ``exc`` represents a ``host_error:*`` enforcement
    failure rather than an interceptor policy denial."""
    reason = getattr(exc.result.verdict, "reason", None)
    return isinstance(reason, str) and reason.startswith(_HOST_ERROR_PREFIX)


# ---------------------------------------------------------------------------
# Fail-closed streaming buffer helpers (spec §12.1 buffered_output: true)
# ---------------------------------------------------------------------------


def _assemble_chat_completion(
    chunks: Sequence[Any], *, fallback_model: str
) -> ChatCompletion:
    """Assemble buffered OpenAI ``ChatCompletionChunk`` items into one
    ``ChatCompletion`` so ``post_model_call`` and ``output`` mediate the
    complete response before any bytes egress."""
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls_acc: dict[tuple[int, str], dict[str, Any]] = {}
    tool_calls_order: list[tuple[int, str]] = []
    active_key_by_idx: dict[int, tuple[int, str]] = {}
    finish_reason: str | None = None
    response_id = ""
    model_name = fallback_model
    created = int(time.time())
    usage: CompletionUsage | None = None

    for chunk in chunks:
        if getattr(chunk, "id", None):
            response_id = chunk.id
        if getattr(chunk, "model", None):
            model_name = chunk.model
        if getattr(chunk, "created", None):
            created = int(chunk.created)
        chunk_usage = getattr(chunk, "usage", None)
        if chunk_usage is not None:
            if isinstance(chunk_usage, CompletionUsage):
                usage = chunk_usage
            elif isinstance(chunk_usage, Mapping):
                usage = CompletionUsage(
                    prompt_tokens=int(chunk_usage.get("prompt_tokens", 0)),
                    completion_tokens=int(
                        chunk_usage.get("completion_tokens", 0)
                    ),
                    total_tokens=int(chunk_usage.get("total_tokens", 0)),
                )
        choices = getattr(chunk, "choices", None) or []
        if not choices:
            continue
        # Find choice index 0 (or reject unexpected multi-choice streams).
        choice = next(
            (c for c in choices if (getattr(c, "index", 0) or 0) == 0),
            choices[0],
        )
        if getattr(choice, "finish_reason", None):
            finish_reason = str(choice.finish_reason)
        delta = getattr(choice, "delta", None)
        if delta is None:
            continue
        if getattr(delta, "content", None):
            content_parts.append(delta.content)
        if getattr(delta, "reasoning_content", None):
            reasoning_parts.append(delta.reasoning_content)
        delta_tcs = getattr(delta, "tool_calls", None) or []
        for tc in delta_tcs:
            idx = getattr(tc, "index", 0) or 0
            tc_id = getattr(tc, "id", None) or ""
            prev_key = active_key_by_idx.get(idx)
            if tc_id and (prev_key is None or prev_key[1] != tc_id):
                key = (idx, tc_id)
                active_key_by_idx[idx] = key
            elif prev_key is not None:
                key = prev_key
            else:
                key = (idx, f"call_{uuid.uuid4().hex[:12]}")
                active_key_by_idx[idx] = key
            if key not in tool_calls_acc:
                tool_calls_acc[key] = {
                    "id": tc_id or key[1],
                    "name": "",
                    "arguments": [],
                    "extra_content": None,
                }
                tool_calls_order.append(key)
            entry = tool_calls_acc[key]
            if tc_id:
                entry["id"] = tc_id
            tc_extra = getattr(tc, "extra_content", None)
            if tc_extra is not None:
                entry["extra_content"] = tc_extra
            fn = getattr(tc, "function", None)
            if fn is not None:
                if getattr(fn, "name", None):
                    entry["name"] += fn.name
                if getattr(fn, "arguments", None):
                    entry["arguments"].append(fn.arguments)

    if finish_reason is None:
        raise RuntimeError(
            "Buffered model stream ended without a finish_reason (truncated "
            "or incomplete stream)."
        )

    assembled_tcs: list[ChatCompletionMessageToolCall] | None = None
    if tool_calls_order:
        assembled_tcs = []
        for key in tool_calls_order:
            entry = tool_calls_acc[key]
            call_id = entry["id"] or f"call_{uuid.uuid4().hex[:12]}"
            raw_args = "".join(entry["arguments"]).strip() or "{}"
            tc_payload: dict[str, Any] = {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": entry["name"],
                    "arguments": raw_args,
                },
            }
            if entry["extra_content"] is not None:
                tc_payload["extra_content"] = entry["extra_content"]
            assembled_tcs.append(
                ChatCompletionMessageToolCall.model_validate(tc_payload)
            )

    msg_payload: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(content_parts) if content_parts else None,
        "tool_calls": assembled_tcs,
    }
    if reasoning_parts:
        msg_payload["reasoning_content"] = "".join(reasoning_parts)
    message = ChatCompletionMessage.model_validate(msg_payload)

    valid_finish = (
        finish_reason
        if finish_reason
        in ("stop", "length", "tool_calls", "content_filter", "function_call")
        else "stop"
    )
    return ChatCompletion(
        id=response_id or f"chatcmpl-{uuid.uuid4().hex[:12]}",
        choices=[
            Choice(
                finish_reason=cast(Any, valid_finish),
                index=0,
                message=message,
            )
        ],
        created=created,
        model=model_name,
        object="chat.completion",
        usage=usage,
    )


def _chunk_char_count(chunk: Any) -> int:
    """Estimate buffered character volume contributed by one stream chunk."""
    total = 0
    for choice in getattr(chunk, "choices", None) or ():
        delta = getattr(choice, "delta", None)
        if delta is None:
            continue
        if isinstance(getattr(delta, "content", None), str):
            total += len(delta.content)
        if isinstance(getattr(delta, "reasoning_content", None), str):
            total += len(delta.reasoning_content)
        for tc in getattr(delta, "tool_calls", None) or ():
            if isinstance(getattr(tc, "id", None), str):
                total += len(tc.id)
            fn = getattr(tc, "function", None)
            if fn is not None:
                if isinstance(getattr(fn, "name", None), str):
                    total += len(fn.name)
                if isinstance(getattr(fn, "arguments", None), str):
                    total += len(fn.arguments)
    return total


def _validate_stream_chunk(chunk: Any) -> None:
    """Reject non-chunk objects so invalid iterables fail closed."""
    if not hasattr(chunk, "choices"):
        raise TypeError(
            "Expected ChatCompletionChunk in model stream, got "
            f"{type(chunk).__name__}"
        )


def materialize_sync_stream(
    stream: Iterable[Any],
    *,
    fallback_model: str,
    max_chunks: int = _DEFAULT_MAX_STREAM_CHUNKS,
    max_chars: int = _DEFAULT_MAX_STREAM_CHARS,
) -> ChatCompletion:
    """Drain a synchronous chunk stream into a bounded ``ChatCompletion``."""
    chunks: list[Any] = []
    buffered_chars = 0
    try:
        for chunk in stream:
            _validate_stream_chunk(chunk)
            if len(chunks) >= max_chunks:
                raise RuntimeError(
                    "Buffered model stream exceeded maximum chunk limit "
                    f"({max_chunks})."
                )
            buffered_chars += _chunk_char_count(chunk)
            if buffered_chars > max_chars:
                raise RuntimeError(
                    "Buffered model stream exceeded maximum character limit "
                    f"({max_chars})."
                )
            chunks.append(chunk)
    finally:
        close_fn = getattr(stream, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                logger.debug(
                    "Error closing buffered sync model stream.", exc_info=True
                )
    if not chunks:
        raise TypeError("Model stream yielded zero ChatCompletionChunk items.")
    return _assemble_chat_completion(chunks, fallback_model=fallback_model)


async def materialize_async_stream(
    stream: AsyncIterable[Any],
    *,
    fallback_model: str,
    max_chunks: int = _DEFAULT_MAX_STREAM_CHUNKS,
    max_chars: int = _DEFAULT_MAX_STREAM_CHARS,
) -> ChatCompletion:
    """Drain an async chunk stream into a bounded ``ChatCompletion``."""
    chunks: list[Any] = []
    buffered_chars = 0
    try:
        async for chunk in stream:
            _validate_stream_chunk(chunk)
            if len(chunks) >= max_chunks:
                raise RuntimeError(
                    "Buffered model stream exceeded maximum chunk limit "
                    f"({max_chunks})."
                )
            buffered_chars += _chunk_char_count(chunk)
            if buffered_chars > max_chars:
                raise RuntimeError(
                    "Buffered model stream exceeded maximum character limit "
                    f"({max_chars})."
                )
            chunks.append(chunk)
    finally:
        aclose_fn = getattr(stream, "aclose", None)
        close_fn = getattr(stream, "close", None)
        try:
            if callable(aclose_fn):
                res = aclose_fn()
                if asyncio.iscoroutine(res):
                    await res
            elif callable(close_fn):
                res = close_fn()
                if asyncio.iscoroutine(res):
                    await res
        except Exception:
            logger.debug(
                "Error closing buffered async model stream.", exc_info=True
            )
    if not chunks:
        raise TypeError("Model stream yielded zero ChatCompletionChunk items.")
    return _assemble_chat_completion(chunks, fallback_model=fallback_model)


def materialize_sync_stream_manager(
    manager: Any,
    *,
    max_chunks: int = _DEFAULT_MAX_STREAM_CHUNKS,
    max_chars: int = _DEFAULT_MAX_STREAM_CHARS,
) -> ChatCompletion:
    """Drain an OpenAI ``ChatCompletionStreamManager`` into a bounded
    ``ChatCompletion``."""
    count = 0
    buffered_chars = 0
    with manager as stream:
        for event in stream:
            count += 1
            if count > max_chunks:
                raise RuntimeError(
                    "Buffered model stream exceeded maximum chunk limit "
                    f"({max_chunks})."
                )
            chunk = getattr(event, "chunk", event)
            buffered_chars += _chunk_char_count(chunk)
            if buffered_chars > max_chars:
                raise RuntimeError(
                    "Buffered model stream exceeded maximum character limit "
                    f"({max_chars})."
                )
        final = stream.get_final_completion()
    if not isinstance(final, ChatCompletion):
        raise TypeError(
            "Expected ChatCompletion from stream manager, got "
            f"{type(final).__name__}"
        )
    return final


async def materialize_async_stream_manager(
    manager: Any,
    *,
    max_chunks: int = _DEFAULT_MAX_STREAM_CHUNKS,
    max_chars: int = _DEFAULT_MAX_STREAM_CHARS,
) -> ChatCompletion:
    """Drain an OpenAI ``AsyncChatCompletionStreamManager`` into a bounded
    ``ChatCompletion``."""
    count = 0
    buffered_chars = 0
    async with manager as stream:
        async for event in stream:
            count += 1
            if count > max_chunks:
                raise RuntimeError(
                    "Buffered model stream exceeded maximum chunk limit "
                    f"({max_chunks})."
                )
            chunk = getattr(event, "chunk", event)
            buffered_chars += _chunk_char_count(chunk)
            if buffered_chars > max_chars:
                raise RuntimeError(
                    "Buffered model stream exceeded maximum character limit "
                    f"({max_chars})."
                )
        final = await stream.get_final_completion()
    if not isinstance(final, ChatCompletion):
        raise TypeError(
            "Expected ChatCompletion from async stream manager, got "
            f"{type(final).__name__}"
        )
    return final


# ---------------------------------------------------------------------------
# Per-step session & ContextVar binding
# ---------------------------------------------------------------------------


def _compute_bridge_timeout(
    emitter: InterceptionEmitter,
    *,
    per_hop_timeout: float | None,
    interceptor_count: int,
    has_resolver: bool,
) -> float | None:
    """Compute a safe outer sync-bridge timeout covering all sequential hops.

    Reads per-binding ``timeout_ms`` and ``approval_resolver_ms`` from the
    public ``emitter.declaration`` when present; returns ``None`` if any
    declared timeout is explicitly unbounded so sync ``step()`` never kills a
    valid declaration/approval call prematurely.
    """
    decl = getattr(emitter, "declaration", None)
    if decl is not None:
        cfg = getattr(decl, "configuration", None) or {}
        timeouts = (
            cfg.get("timeouts") if isinstance(cfg, Mapping) else None
        ) or {}
        default_ms = timeouts.get("interceptor_ms")
        resolver_ms = timeouts.get("approval_resolver_ms")
        bindings = getattr(decl, "bindings", None) or ()
        total_s = 0.0
        for binding in bindings:
            b_ms = (
                binding.get("timeout_ms", default_ms)
                if isinstance(binding, Mapping)
                else getattr(binding, "timeout_ms", default_ms)
            )
            if b_ms is None:
                return None
            total_s += float(b_ms) / 1000.0
        if not bindings:
            if default_ms is None:
                return None
            total_s = float(default_ms) / 1000.0
        approval_cfg = (
            cfg.get("approval") if isinstance(cfg, Mapping) else None
        ) or {}
        if approval_cfg.get("resolver") is not None:
            if resolver_ms is None:
                return None
            # Budget up to max(1, len(bindings)) approval calls (resume).
            total_s += max(1, len(bindings)) * (float(resolver_ms) / 1000.0)
        return total_s + _BRIDGE_TIMEOUT_GRACE

    hop = per_hop_timeout
    if hop is None:
        raw = getattr(emitter, "_timeout", None)
        if (
            isinstance(raw, (int, float))
            and not isinstance(raw, bool)
            and raw > 0
        ):
            hop = float(raw)
    if hop is None:
        return None
    count = max(1, interceptor_count)
    resolver_budget = 0.0
    if has_resolver or getattr(emitter, "_resolver", None) is not None:
        res_t = getattr(emitter, "_resolver_timeout", None)
        if res_t is None and has_resolver:
            resolver_budget = count * hop
        elif (
            isinstance(res_t, (int, float))
            and not isinstance(res_t, bool)
            and res_t > 0
        ):
            resolver_budget = count * float(res_t)
    return (count * hop) + resolver_budget + _BRIDGE_TIMEOUT_GRACE


def is_agent_hooks_exception(exc: BaseException) -> bool:
    """Return True if ``exc`` is a governance halt that must propagate."""
    if isinstance(exc, AgentHooksWriteBackError):
        return True
    try:
        from agent_hooks import InterceptionBlocked
    except ImportError:
        return False
    return isinstance(exc, InterceptionBlocked)


class _AgentHooksSession:
    """Active governance session bound to one ``ChatAgent`` step."""

    __slots__ = (
        "_bridge",
        "_builder",
        "_config",
        "_deadline",
        "_emitter",
        "_outer_timeout",
        "_owner",
        "_session_scoped",
        "_shutdown_emitted",
        "_started",
    )

    def __init__(
        self,
        config: AgentHooksConfig,
        *,
        owner: object,
        agent_id: str,
        agent_name: str | None,
        sync_mode: bool,
        step_timeout: float | None = None,
    ) -> None:
        _require_sdk()
        from agent_hooks import (
            AgentContextBuilder,
            EnforcementMode,
            InterceptionEmitter,
        )

        self._config = config
        self._owner = owner
        self._started = False
        self._shutdown_emitted = False
        self._bridge: _SyncAsyncBridge | None = None
        self._deadline: float | None = (
            time.monotonic() + float(step_timeout)
            if step_timeout is not None and step_timeout > 0
            else None
        )

        if config.emitter is not None and config.builder is not None:
            self._emitter = config.emitter
            self._builder = config.builder
            self._session_scoped = False
            n_reg = len(getattr(self._emitter, "_interceptors", ()))
            self._outer_timeout = _compute_bridge_timeout(
                self._emitter,
                per_hop_timeout=None,
                interceptor_count=n_reg,
                has_resolver=False,
            )
        elif config.declaration is not None and config.registry is not None:
            emitter = InterceptionEmitter.from_declaration(
                config.declaration, config.registry
            )
            if config.record_sink is not None:
                emitter.set_record_sink(config.record_sink)
            self._emitter = emitter
            self._builder = AgentContextBuilder(
                agent_id=agent_id,
                framework=_FRAMEWORK_NAME,
                session_id=str(uuid.uuid4()),
                agent_name=agent_name,
                session_started_at=datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%S.%fZ"
                ),
            )
            if config.l2_fields:
                self._builder.with_l2(**copy.deepcopy(dict(config.l2_fields)))
            self._session_scoped = True
            n_reg = len(getattr(emitter, "_interceptors", ()))
            self._outer_timeout = _compute_bridge_timeout(
                emitter,
                per_hop_timeout=None,
                interceptor_count=n_reg,
                has_resolver=False,
            )
        else:
            mode = (
                config.mode
                if config.mode is not None
                else EnforcementMode.ENFORCE
            )
            emitter = InterceptionEmitter(
                mode=mode,
                resolver=config.resolver,
                timeout=config.timeout,
                composition=config.composition,
                identity_provider=config.identity_provider,
            )
            if config.max_records is not None:
                emitter.set_max_records(config.max_records)
            if config.record_sink is not None:
                emitter.set_record_sink(config.record_sink)
            for binding in config.interceptors:
                emitter.register(
                    cast("Interceptor", binding.interceptor),
                    name=binding.name,
                    at=binding.at,
                )
            self._emitter = emitter
            self._builder = AgentContextBuilder(
                agent_id=agent_id,
                framework=_FRAMEWORK_NAME,
                session_id=str(uuid.uuid4()),
                agent_name=agent_name,
                session_started_at=datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%S.%fZ"
                ),
            )
            if config.l2_fields:
                self._builder.with_l2(**copy.deepcopy(dict(config.l2_fields)))
            self._session_scoped = True
            self._outer_timeout = _compute_bridge_timeout(
                emitter,
                per_hop_timeout=config.timeout,
                interceptor_count=len(config.interceptors),
                has_resolver=config.resolver is not None,
            )

        # Start the sync worker thread LAST so any fallible emitter/declaration
        # setup above cannot leak an unowned thread or event loop.
        if sync_mode:
            self._bridge = _SyncAsyncBridge()

    @property
    def max_stream_chunks(self) -> int:
        return self._config.max_stream_chunks

    @property
    def max_stream_chars(self) -> int:
        return self._config.max_stream_chars

    def _effective_sync_timeout(self, timeout: float | None) -> float | None:
        bound = timeout if timeout is not None else self._outer_timeout
        if self._deadline is not None:
            remaining = max(0.05, self._deadline - time.monotonic())
            bound = remaining if bound is None else min(bound, remaining)
        return bound

    @property
    def emitter(self) -> InterceptionEmitter:
        return self._emitter

    @property
    def builder(self) -> AgentContextBuilder:
        return self._builder

    @property
    def session_scoped(self) -> bool:
        return self._session_scoped

    def _run_sync(
        self, coro: Coroutine[Any, Any, _T], *, timeout: float | None = None
    ) -> _T:
        if self._bridge is None:
            coro.close()
            raise RuntimeError(
                "Synchronous emission called on an async AgentHooks session."
            )
        effective_timeout = self._effective_sync_timeout(timeout)
        return self._bridge.run(coro, timeout=effective_timeout)

    def close_sync(self) -> None:
        if self._bridge is not None:
            self._bridge.close()

    # ---- Point 1: agent_startup --------------------------------------------

    async def aemit_startup(self, tools_registered: Sequence[str]) -> None:
        if not self._session_scoped:
            return
        self._started = True
        ctx = self._builder.agent_startup(
            tools_registered=sorted(set(tools_registered))
        )
        await self._emitter.emit(ctx)

    def emit_startup(self, tools_registered: Sequence[str]) -> None:
        if not self._session_scoped:
            return
        self._run_sync(self.aemit_startup(tools_registered))

    # ---- Point 2: input ----------------------------------------------------

    async def aemit_input(self, message: BaseMessage) -> BaseMessage:
        before = _project_input_content(message)
        ctx = self._builder.input(
            content=copy.deepcopy(before),
            role=_input_role_str(message),
        )
        outcome = await self._emitter.emit(ctx)
        return _apply_input_transform(message, before, outcome.target)

    def emit_input(self, message: BaseMessage) -> BaseMessage:
        return self._run_sync(self.aemit_input(message))

    # ---- Point 3: pre_model_call -------------------------------------------

    async def aemit_pre_model_call(
        self,
        *,
        model_id: str,
        openai_messages: Sequence[Any],
        tool_schemas: Sequence[Mapping[str, Any]] | None,
    ) -> tuple[list[Any], str]:
        request_id = str(uuid.uuid4())
        before = _project_openai_messages(openai_messages)
        projected_tools = _project_tool_declarations(tool_schemas)
        ctx = self._builder.pre_model_call(
            model_id=model_id,
            messages=copy.deepcopy(before),
            tools=projected_tools,
            request_id=request_id,
        )
        outcome = await self._emitter.emit(ctx)
        effective = _apply_pre_model_transform(
            openai_messages, before, outcome.target
        )
        return effective, request_id

    def emit_pre_model_call(
        self,
        *,
        model_id: str,
        openai_messages: Sequence[Any],
        tool_schemas: Sequence[Mapping[str, Any]] | None,
    ) -> tuple[list[Any], str]:
        return self._run_sync(
            self.aemit_pre_model_call(
                model_id=model_id,
                openai_messages=openai_messages,
                tool_schemas=tool_schemas,
            )
        )

    # ---- Point 4: post_model_call ------------------------------------------

    async def aemit_post_model_call(
        self,
        *,
        model_id: str,
        response: ModelResponse,
        request_id: str,
        role_name: str,
        role_type: RoleType,
    ) -> ModelResponse:
        before_content = _project_model_response_content(response)
        before_tool_calls = _project_tool_calls(response.tool_call_requests)
        finish_reason = (
            response.finish_reasons[0] if response.finish_reasons else "stop"
        )
        ctx = self._builder.post_model_call(
            model_id=model_id,
            content=copy.deepcopy(before_content),
            tool_calls=copy.deepcopy(before_tool_calls),
            finish_reason=finish_reason,
            usage=_project_usage(response.usage_dict),
            request_id=request_id,
        )
        outcome = await self._emitter.emit(ctx)
        return _apply_post_model_transform(
            response,
            before_content,
            before_tool_calls,
            outcome.target,
            role_name=role_name,
            role_type=role_type,
        )

    def emit_post_model_call(
        self,
        *,
        model_id: str,
        response: ModelResponse,
        request_id: str,
        role_name: str,
        role_type: RoleType,
    ) -> ModelResponse:
        return self._run_sync(
            self.aemit_post_model_call(
                model_id=model_id,
                response=response,
                request_id=request_id,
                role_name=role_name,
                role_type=role_type,
            )
        )

    # ---- Point 5: pre_tool_call --------------------------------------------

    async def aemit_pre_tool_call(
        self,
        *,
        call_id: str,
        name: str,
        args: Mapping[str, Any],
    ) -> tuple[bool, dict[str, Any], str | None]:
        """Emit ``pre_tool_call``.

        Returns ``(allowed, effective_args, blocked_message)``. Re-raises
        ``InterceptionBlocked`` on ``host_error:*`` so enforcement failures
        terminate the step fail-closed.
        """
        from agent_hooks import InterceptionBlocked

        before_wire = cast(dict[str, Any], _make_json_safe(dict(args)))
        ctx = self._builder.pre_tool_call(
            call_id=call_id,
            name=name,
            args=copy.deepcopy(before_wire),
        )
        try:
            outcome = await self._emitter.emit(ctx)
        except InterceptionBlocked as exc:
            if _is_host_error_block(exc):
                logger.error(
                    "agent-hooks pre_tool_call host_error (session=%s "
                    "seq=%s tool=%s call_id=%s reason=%s); halting step.",
                    exc.result.session_id,
                    exc.result.sequence,
                    name,
                    call_id,
                    exc.result.verdict.reason,
                )
                raise
            logger.warning(
                "agent-hooks pre_tool_call denied (session=%s seq=%s "
                "tool=%s call_id=%s reason=%s).",
                exc.result.session_id,
                exc.result.sequence,
                name,
                call_id,
                exc.result.verdict.reason,
            )
            # Redact denied args so policy-rejected values never persist in
            # assistant tool_calls history or reach later model turns.
            return False, {}, BLOCKED_TOOL_CALL_MESSAGE
        effective = _apply_pre_tool_transform(
            args, before_wire, outcome.target
        )
        return True, effective, None

    def emit_pre_tool_call(
        self,
        *,
        call_id: str,
        name: str,
        args: Mapping[str, Any],
    ) -> tuple[bool, dict[str, Any], str | None]:
        return self._run_sync(
            self.aemit_pre_tool_call(call_id=call_id, name=name, args=args)
        )

    # ---- Point 6: post_tool_call -------------------------------------------

    async def aemit_post_tool_call(
        self,
        *,
        call_id: str,
        name: str,
        args: Mapping[str, Any],
        value: Any,
        is_error: bool,
        duration_ms: float | None,
    ) -> tuple[bool, Any]:
        """Emit ``post_tool_call``.

        Returns ``(allowed, effective_value)``. On a policy denial the raw
        tool result is discarded and replaced with
        :data:`BLOCKED_TOOL_RESULT_MESSAGE`. On a ``host_error:*`` denial,
        ``InterceptionBlocked`` propagates to halt the step fail-closed.
        """
        from agent_hooks import InterceptionBlocked

        wire_args = cast(dict[str, Any], _make_json_safe(dict(args)))
        before_wire = _make_json_safe(value)
        ctx = self._builder.post_tool_call(
            call_id=call_id,
            name=name,
            args=wire_args,
            value=copy.deepcopy(before_wire),
            is_error=is_error,
            duration_ms=duration_ms,
        )
        try:
            outcome = await self._emitter.emit(ctx)
        except InterceptionBlocked as exc:
            if _is_host_error_block(exc):
                logger.error(
                    "agent-hooks post_tool_call host_error (session=%s "
                    "seq=%s tool=%s call_id=%s reason=%s); halting step.",
                    exc.result.session_id,
                    exc.result.sequence,
                    name,
                    call_id,
                    exc.result.verdict.reason,
                )
                raise
            logger.warning(
                "agent-hooks post_tool_call denied (session=%s seq=%s "
                "tool=%s call_id=%s reason=%s).",
                exc.result.session_id,
                exc.result.sequence,
                name,
                call_id,
                exc.result.verdict.reason,
            )
            return False, BLOCKED_TOOL_RESULT_MESSAGE
        effective = _apply_post_tool_transform(
            value, before_wire, outcome.target
        )
        return True, effective

    def emit_post_tool_call(
        self,
        *,
        call_id: str,
        name: str,
        args: Mapping[str, Any],
        value: Any,
        is_error: bool,
        duration_ms: float | None,
    ) -> tuple[bool, Any]:
        return self._run_sync(
            self.aemit_post_tool_call(
                call_id=call_id,
                name=name,
                args=args,
                value=value,
                is_error=is_error,
                duration_ms=duration_ms,
            )
        )

    # ---- Point 7: output ---------------------------------------------------

    async def aemit_output(
        self,
        response: ModelResponse,
        *,
        role_name: str,
        role_type: RoleType,
    ) -> ModelResponse:
        before = _project_model_response_content(response)
        ctx = self._builder.output(content=copy.deepcopy(before))
        outcome = await self._emitter.emit(ctx)
        return _apply_output_transform(
            response,
            before,
            outcome.target,
            role_name=role_name,
            role_type=role_type,
        )

    def emit_output(
        self,
        response: ModelResponse,
        *,
        role_name: str,
        role_type: RoleType,
    ) -> ModelResponse:
        return self._run_sync(
            self.aemit_output(
                response, role_name=role_name, role_type=role_type
            )
        )

    # ---- Point 8: agent_shutdown -------------------------------------------

    async def aemit_shutdown(
        self, reason: str, *, suppress_cancel: bool = False
    ) -> None:
        if (
            not self._session_scoped
            or not self._started
            or self._shutdown_emitted
        ):
            return
        self._shutdown_emitted = True
        ctx = self._builder.agent_shutdown(reason=reason)
        task = asyncio.create_task(self._emitter.emit_unchecked(ctx))
        try:
            await asyncio.wait_for(task, timeout=_SHUTDOWN_TIMEOUT)
        except asyncio.TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            logger.warning(
                "agent-hooks agent_shutdown timed out after %.1fs "
                "(reason=%s).",
                _SHUTDOWN_TIMEOUT,
                reason,
            )
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            logger.warning(
                "agent-hooks agent_shutdown cancelled during cleanup "
                "(reason=%s).",
                reason,
            )
            if not suppress_cancel:
                raise
        except Exception:
            logger.warning(
                "agent-hooks agent_shutdown emission failed (reason=%s).",
                reason,
                exc_info=True,
            )

    def emit_shutdown(self, reason: str) -> None:
        if (
            not self._session_scoped
            or not self._started
            or self._shutdown_emitted
        ):
            return
        if self._bridge is not None and self._bridge.poisoned:
            self._shutdown_emitted = True
            logger.warning(
                "Skipping agent_shutdown on poisoned sync bridge (reason=%s).",
                reason,
            )
            return
        try:
            self._run_sync(
                self.aemit_shutdown(reason, suppress_cancel=True),
                timeout=_SHUTDOWN_TIMEOUT + 1.0,
            )
        except Exception:
            logger.warning(
                "agent-hooks sync agent_shutdown emission failed (reason=%s).",
                reason,
                exc_info=True,
            )


_ACTIVE_SESSION: ContextVar[_AgentHooksSession | None] = ContextVar(
    "camel_agent_hooks_active_session", default=None
)


def get_active_hooks_session(
    owner: object | None = None,
) -> _AgentHooksSession | None:
    """Return the active :class:`_AgentHooksSession` for the current task.

    When ``owner`` is supplied, only a session owned by that exact agent
    instance is returned so an ungoverned sub-agent invoked inside a tool
    never emits into an outer agent's session.
    """
    session = _ACTIVE_SESSION.get()
    if session is None:
        return None
    if owner is not None and session._owner is not owner:
        return None
    return session


def enter_hooks_session(
    session: _AgentHooksSession,
) -> Token[_AgentHooksSession | None]:
    """Bind ``session`` to the current execution context."""
    return _ACTIVE_SESSION.set(session)


def exit_hooks_session(token: Token[_AgentHooksSession | None]) -> None:
    """Restore the previous active hooks session."""
    _ACTIVE_SESSION.reset(token)
