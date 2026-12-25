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
from __future__ import annotations

import asyncio
import atexit
import base64
import concurrent.futures
import copy
import functools
import hashlib
import inspect
import json
import os
import random
import re
import tempfile
import textwrap
import threading
import time
import uuid
import warnings
from contextlib import aclosing
from contextvars import copy_context
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncGenerator,
    Callable,
    Dict,
    Generator,
    List,
    Optional,
    Set,
    Tuple,
    Type,
    Union,
    cast,
)

from openai import (
    AsyncStream,
    RateLimitError,
    Stream,
)
from pydantic import BaseModel, ValidationError

try:
    from anthropic import RateLimitError as AnthropicRateLimitError
except ImportError:
    AnthropicRateLimitError = None  # type: ignore[assignment,misc]

from camel.agents._types import ModelResponse, ToolCallRequest
from camel.agents._utils import (
    build_default_summary_prompt,
    convert_to_function_tool,
    convert_to_schema,
    get_info_dict,
    handle_logprobs,
)
from camel.agents.base import BaseAgent
from camel.logger import get_logger
from camel.memories import (
    AgentMemory,
    ChatHistoryMemory,
    MemoryRecord,
    ScoreBasedContextCreator,
)
from camel.messages import (
    BaseMessage,
    FunctionCallingMessage,
    OpenAIMessage,
)
from camel.models import (
    BaseModelBackend,
    ModelFactory,
    ModelManager,
    ModelProcessingError,
)
from camel.models._utils import extract_thinking_from_content
from camel.prompts import TextPrompt
from camel.responses import ChatAgentResponse
from camel.storages import JsonStorage
from camel.toolkits import FunctionTool, RegisteredAgentToolkit
from camel.types import (
    ChatCompletion,
    ChatCompletionChunk,
    ModelPlatformType,
    ModelType,
    OpenAIBackendRole,
    RoleType,
)
from camel.types.agents import ToolCallingRecord
from camel.utils import (
    Constants,
    get_model_encoding,
    model_from_json_schema,
    traceroot,
)
from camel.utils import observe as noop_observe
from camel.utils.commons import dependencies_required, safe_model_dump
from camel.utils.context_utils import ContextUtility
from camel.utils.stream_utils import close_async_stream
from camel.utils.tool_result import ToolResult

if TYPE_CHECKING:
    from opentelemetry.context import Context  # type: ignore[import]

    from camel.hooks.agent_hooks import AgentHooksConfig, _AgentHooksSession
    from camel.terminators import ResponseTerminator

logger = get_logger(__name__)

# Cleanup temp files on exit
_temp_files: Set[str] = set()
_temp_files_lock = threading.Lock()


def _cleanup_temp_files():
    with _temp_files_lock:
        for path in _temp_files:
            try:
                os.unlink(path)
            except Exception:
                pass


atexit.register(_cleanup_temp_files)

# AgentOps decorator setting
try:
    if os.getenv("AGENTOPS_API_KEY") is not None:
        from agentops import track_agent
    else:
        raise ImportError
except (ImportError, AttributeError):
    from camel.utils import track_agent

# Keep the existing Langfuse decorators separate from traceroot.
observe = noop_observe
if os.environ.get("LANGFUSE_ENABLED", "False").lower() == "true":
    try:
        from langfuse.decorators import observe as langfuse_observe

        observe = langfuse_observe
    except ImportError:
        pass


# Collect rate-limit error types from whichever provider SDKs are installed.
# RateLimitError from openai is always present; anthropic's is optional.
_RATE_LIMIT_ERRORS: tuple = tuple(
    e for e in [RateLimitError, AnthropicRateLimitError] if e is not None
)

SIMPLE_FORMAT_PROMPT = TextPrompt(
    textwrap.dedent(
        """\
        Please format the following content:

        {content}
        """
    )
)


@dataclass
class _ToolOutputHistoryEntry:
    tool_name: str
    tool_call_id: str
    result_text: str
    record_uuids: List[str]
    record_timestamps: List[float]
    cached: bool = False


class StreamContentAccumulator:
    r"""Manages content accumulation across streaming responses to ensure
    all responses contain complete cumulative content."""

    def __init__(self):
        self.base_content = ""  # Content before tool calls
        self.current_content = []  # Accumulated streaming fragments
        self.tool_status_messages = []  # Accumulated tool status messages
        self.reasoning_content = []  # Accumulated reasoning content
        self.is_reasoning_phase = True  # Track if we're in reasoning phase

    def set_base_content(self, content: str):
        r"""Set the base content (usually empty or pre-tool content)."""
        self.base_content = content

    def add_streaming_content(self, new_content: str):
        r"""Add new streaming content."""
        self.current_content.append(new_content)
        self.is_reasoning_phase = (
            False  # Once we get content, we're past reasoning
        )

    def add_reasoning_content(self, new_reasoning: str):
        r"""Add new reasoning content."""
        self.reasoning_content.append(new_reasoning)

    def add_tool_status(self, status_message: str):
        r"""Add a tool status message."""
        self.tool_status_messages.append(status_message)

    def get_full_content(self) -> str:
        r"""Get the complete accumulated content."""
        tool_messages = "".join(self.tool_status_messages)
        current = "".join(self.current_content)
        return self.base_content + tool_messages + current

    def get_full_reasoning_content(self) -> str:
        r"""Get the complete accumulated reasoning content."""
        return "".join(self.reasoning_content)

    def get_content_with_new_status(self, status_message: str) -> str:
        r"""Get content with a new status message appended."""
        tool_messages = "".join([*self.tool_status_messages, status_message])
        current = "".join(self.current_content)
        return self.base_content + tool_messages + current

    def reset_streaming_content(self):
        r"""Reset only the streaming content, keep base and tool status."""
        self.current_content = []
        self.reasoning_content = []
        self.is_reasoning_phase = True


class StreamingChatAgentResponse:
    r"""A wrapper that makes streaming responses compatible with
    non-streaming code.

    This class wraps a Generator[ChatAgentResponse, None, None] and provides
    the same interface as ChatAgentResponse, so existing code doesn't need to
    change.
    """

    def __init__(self, generator: Generator[ChatAgentResponse, None, None]):
        self._generator = generator
        self._current_response: Optional[ChatAgentResponse] = None
        self._responses: List[ChatAgentResponse] = []
        self._consumed = False

    def _ensure_latest_response(self):
        r"""Ensure we have the latest response by consuming the generator."""
        if not self._consumed:
            for response in self._generator:
                self._responses.append(response)
                self._current_response = response
            self._consumed = True

    @property
    def msgs(self) -> List[BaseMessage]:
        r"""Get messages from the latest response."""
        self._ensure_latest_response()
        if self._current_response:
            return self._current_response.msgs
        return []

    @property
    def terminated(self) -> bool:
        r"""Get terminated status from the latest response."""
        self._ensure_latest_response()
        if self._current_response:
            return self._current_response.terminated
        return False

    @property
    def info(self) -> Dict[str, Any]:
        r"""Get info from the latest response."""
        self._ensure_latest_response()
        if self._current_response:
            return self._current_response.info
        return {}

    @property
    def msg(self):
        r"""Get the single message if there's exactly one message."""
        self._ensure_latest_response()
        if self._current_response:
            return self._current_response.msg
        return None

    def __iter__(self):
        r"""Make this object iterable."""
        if self._consumed:
            # If already consumed, iterate over stored responses
            yield from self._responses
        else:
            # A preview may stop iterating and read the final response later.
            for response in self._generator:
                self._responses.append(response)
                self._current_response = response
                yield response
            self._consumed = True

    def close(self) -> None:
        r"""Release an unfinished stream without consuming more tokens."""
        if not self._consumed:
            self._generator.close()
            self._consumed = True

    def __getattr__(self, name):
        r"""Forward any other attribute access to the latest response."""
        self._ensure_latest_response()
        if self._current_response and hasattr(self._current_response, name):
            return getattr(self._current_response, name)
        raise AttributeError(
            f"'StreamingChatAgentResponse' object has no attribute '{name}'"
        )


class AsyncStreamingChatAgentResponse:
    r"""A wrapper that makes async streaming responses awaitable and
    compatible with non-streaming code.

    This class wraps an AsyncGenerator[ChatAgentResponse, None] and provides
    both awaitable and async iterable interfaces.
    """

    def __init__(
        self, async_generator: AsyncGenerator[ChatAgentResponse, None]
    ):
        self._async_generator = async_generator
        self._current_response: Optional[ChatAgentResponse] = None
        self._responses: List[ChatAgentResponse] = []
        self._consumed = False
        self._close_lock = asyncio.Lock()

    async def _ensure_latest_response(self):
        r"""Ensure the latest response by consuming the async generator."""
        if not self._consumed:
            async for response in self._async_generator:
                self._responses.append(response)
                self._current_response = response
            self._consumed = True

    async def _get_final_response(self) -> ChatAgentResponse:
        r"""Get the final response after consuming the entire stream."""
        await self._ensure_latest_response()
        if self._current_response:
            return self._current_response
        # Return a default response if nothing was consumed
        return ChatAgentResponse(msgs=[], terminated=False, info={})

    def __await__(self):
        r"""Make this object awaitable - returns the final response."""
        return self._get_final_response().__await__()

    def __aiter__(self):
        r"""Make this object async iterable."""
        if self._consumed:
            # If already consumed, create async iterator from stored responses
            async def _async_iter():
                for response in self._responses:
                    yield response

            return _async_iter()
        else:
            # If not consumed, consume and yield
            async def _consume_and_yield():
                async for response in self._async_generator:
                    self._responses.append(response)
                    self._current_response = response
                    yield response
                self._consumed = True

            return _consume_and_yield()

    async def aclose(self) -> None:
        r"""Release an unfinished stream without consuming more tokens."""
        async with self._close_lock:
            if not self._consumed:
                await self._async_generator.aclose()
                self._consumed = True


@track_agent(name="ChatAgent")
class ChatAgent(BaseAgent):
    r"""Class for managing conversations of CAMEL Chat Agents.

    Args:
        system_message (Union[BaseMessage, str], optional): The system message
            for the chat agent. (default: :obj:`None`)
        model (Union[BaseModelBackend, Tuple[str, str], str, ModelType,
            Tuple[ModelPlatformType, ModelType], List[BaseModelBackend],
            List[str], List[ModelType], List[Tuple[str, str]],
            List[Tuple[ModelPlatformType, ModelType]]], optional):
            The model backend(s) to use. Can be a single instance,
            a specification (string, enum, tuple), or a list of instances
            or specifications to be managed by `ModelManager`. If a list of
            specifications (not `BaseModelBackend` instances) is provided,
            they will be instantiated using `ModelFactory`. (default:
            :obj:`ModelPlatformType.DEFAULT` with `ModelType.DEFAULT`)
        memory (AgentMemory, optional): The agent memory for managing chat
            messages. If `None`, a :obj:`ChatHistoryMemory` will be used.
            (default: :obj:`None`)
        message_window_size (int, optional): The maximum number of previous
            messages to include in the context window. If `None`, no windowing
            is performed. (default: :obj:`None`)
        summarize_threshold (int, optional): The percentage of the context
            window that triggers summarization. If `None`, will trigger
            summarization when the context window is full.
            (default: :obj:`None`)
        token_limit (int, optional): The maximum number of tokens allowed for
            the context window. If `None`, uses the model's default token
            limit. This can be used to restrict the context size below the
            model's maximum capacity. (default: :obj:`None`)
        output_language (str, optional): The language to be output by the
            agent. (default: :obj:`None`)
        tools (Optional[List[Union[FunctionTool, Callable]]], optional): List
            of available :obj:`FunctionTool` or :obj:`Callable`. (default:
            :obj:`None`)
        toolkits_to_register_agent (Optional[List[RegisteredAgentToolkit]],
            optional): List of toolkit instances that inherit from
            :obj:`RegisteredAgentToolkit`. The agent will register itself with
            these toolkits, allowing them to access the agent instance. Note:
            This does NOT add the toolkit's tools to the agent. To use tools
            from these toolkits, pass them explicitly via the `tools`
            parameter. (default: :obj:`None`)
        external_tools (Optional[List[Union[FunctionTool, Callable,
            Dict[str, Any]]]], optional): List of external tools
            (:obj:`FunctionTool` or :obj:`Callable` or :obj:`Dict[str, Any]`)
            bind to one chat agent. When these tools are called, the agent will
            directly return the request instead of processing it.
            (default: :obj:`None`)
        response_terminators (List[ResponseTerminator], optional): List of
            :obj:`ResponseTerminator` to check if task is complete. When set,
            the agent will keep prompting the model until a terminator signals
            completion. Note: You must define the termination signal (e.g.,
            a keyword) in your system prompt so the model knows what to output.
            (default: :obj:`None`)
        scheduling_strategy (str): name of function that defines how to select
            the next model in ModelManager. (default: :str:`round_robin`)
        max_iteration (Optional[int], optional): Maximum number of model
            calling iterations allowed per step. If `None` (default), there's
            no explicit limit. If `1`, it performs a single model call. If `N
            > 1`, it allows up to N model calls. (default: :obj:`None`)
        agent_id (str, optional): The ID of the agent. If not provided, a
            random UUID will be generated. (default: :obj:`None`)
        stop_event (Optional[threading.Event], optional): Event to signal
            termination of the agent's operation. When set, the agent will
            terminate its execution. (default: :obj:`None`)
        tool_execution_timeout (Optional[float], optional): Timeout
            for individual tool execution. If None, wait indefinitely.
        mask_tool_output (Optional[bool]): Whether to return a sanitized
            placeholder instead of the raw tool output. (default: :obj:`False`)
        pause_event (Optional[Union[threading.Event, asyncio.Event]]): Event to
            signal pause of the agent's operation. When clear, the agent will
            pause its execution. Use threading.Event for sync operations or
            asyncio.Event for async operations. (default: :obj:`None`)
        prune_tool_calls_from_memory (bool): Whether to clean tool
            call messages from memory after response generation to save token
            usage. When enabled, removes FUNCTION/TOOL role messages and
            ASSISTANT messages with tool_calls after each step.
            (default: :obj:`False`)
        enable_snapshot_clean (bool, optional): Whether to clean snapshot
            markers and references from historical tool outputs in memory.
            This removes verbose DOM markers (like [ref=...]) from older tool
            results while keeping the latest output intact for immediate use.
            (default: :obj:`False`)
        retry_attempts (int, optional): Maximum number of retry attempts for
            rate limit errors. (default: :obj:`3`)
        retry_delay (float, optional): Initial delay in seconds between
            retries. Uses exponential backoff. (default: :obj:`1.0`)
        step_timeout (Optional[float], optional): Timeout in seconds for the
            entire step operation. If None, no timeout is applied.
            (default: :obj:`None`)
        on_request_usage (Optional[Callable[[Dict[str, Any]], Any]],
            optional): Callback triggered after each LLM request completes.
            Useful for real-time token metering within a single step loop.
            The callback receives a payload with per-request usage and
            cumulative step usage.
            (default: :obj:`None`)
        stream_accumulate (Optional[bool], optional): When True, partial
            streaming updates return accumulated content. When False, partial
            updates return only the incremental delta (recommended).
            If None, defaults to False with a deprecation warning for users
            who previously relied on the old default (True).
            (default: :obj:`None`, which behaves as :obj:`False`)
        summary_window_ratio (float, optional): Maximum fraction of the total
            context window that can be occupied by summary information. Used
            to limit how much of the model's context is reserved for
            summarization results. (default: :obj:`0.6`)
        tool_log_dir (Optional[Union[str, Path]]): Directory used to save full
            tool outputs when they are truncated. If `None`, full outputs are
            not saved. Saved files contain raw tool output and are not removed
            automatically, so use an appropriately protected directory. Paths
            refer to the host running the agent and may not be accessible
            inside sandboxed tools. (default: :obj:`None`)
        agent_hooks (Optional[AgentHooksConfig], optional): Optional
            AGENT-HOOKS-0.1 governance configuration built via
            :mod:`camel.hooks`. When set, all eight lifecycle seams are
            enforced fail-closed (requires ``camel-ai[agent-hooks]``).
            (default: :obj:`None`)
    """

    def __init__(
        self,
        system_message: Optional[Union[BaseMessage, str]] = None,
        model: Optional[
            Union[
                BaseModelBackend,
                ModelManager,
                Tuple[str, str],
                str,
                ModelType,
                Tuple[ModelPlatformType, ModelType],
                List[BaseModelBackend],
                List[str],
                List[ModelType],
                List[Tuple[str, str]],
                List[Tuple[ModelPlatformType, ModelType]],
            ]
        ] = None,
        memory: Optional[AgentMemory] = None,
        message_window_size: Optional[int] = None,
        summarize_threshold: Optional[int] = 50,
        token_limit: Optional[int] = None,
        output_language: Optional[str] = None,
        tools: Optional[List[Union[FunctionTool, Callable]]] = None,
        toolkits_to_register_agent: Optional[
            List[RegisteredAgentToolkit]
        ] = None,
        external_tools: Optional[
            List[Union[FunctionTool, Callable, Dict[str, Any]]]
        ] = None,
        response_terminators: Optional[List[ResponseTerminator]] = None,
        scheduling_strategy: str = "round_robin",
        max_iteration: Optional[int] = None,
        agent_id: Optional[str] = None,
        stop_event: Optional[threading.Event] = None,
        tool_execution_timeout: Optional[float] = Constants.TIMEOUT_THRESHOLD,
        mask_tool_output: bool = False,
        pause_event: Optional[Union[threading.Event, asyncio.Event]] = None,
        prune_tool_calls_from_memory: bool = False,
        enable_snapshot_clean: bool = False,
        retry_attempts: int = 3,
        retry_delay: float = 1.0,
        step_timeout: Optional[float] = Constants.TIMEOUT_THRESHOLD,
        on_request_usage: Optional[Callable[[Dict[str, Any]], Any]] = None,
        stream_accumulate: Optional[bool] = None,
        summary_window_ratio: float = 0.6,
        tool_log_dir: Optional[Union[str, Path]] = None,
        agent_hooks: Optional[AgentHooksConfig] = None,
    ) -> None:
        if isinstance(model, ModelManager):
            self.model_backend = model
        else:
            # Resolve model backends and set up model manager
            resolved_models = self._resolve_models(model)
            self.model_backend = ModelManager(
                resolved_models,
                scheduling_strategy=scheduling_strategy,
            )
        self.model_type = self.model_backend.model_type

        # Assign unique ID
        self.agent_id = agent_id if agent_id else str(uuid.uuid4())

        self._enable_snapshot_clean = enable_snapshot_clean
        self._tool_output_history: List[_ToolOutputHistoryEntry] = []

        # Set up memory
        if token_limit is not None:
            effective_token_limit = token_limit
        else:
            effective_token_limit = self.model_backend.token_limit
        context_creator = ScoreBasedContextCreator(
            self.model_backend.token_counter,
            effective_token_limit,
        )
        self._token_limit = effective_token_limit
        self._summary_token_count = 0

        self._memory: AgentMemory = memory or ChatHistoryMemory(
            context_creator,
            window_size=message_window_size,
            agent_id=self.agent_id,
        )

        # So we don't have to pass agent_id when we define memory
        if memory is not None:
            self._memory.agent_id = self.agent_id

        # Set up system message and initialize messages
        self._original_system_message = (
            BaseMessage.make_system_message(system_message)
            if isinstance(system_message, str)
            else system_message
        )
        self._output_language = output_language
        self._system_message = (
            self._generate_system_message_for_output_language()
        )
        self.init_messages()

        # Set up summarize threshold with validation
        if summarize_threshold is not None:
            if not (0 < summarize_threshold <= 100):
                raise ValueError(
                    f"summarize_threshold must be between 0 and 100, "
                    f"got {summarize_threshold}"
                )
            logger.info(
                f"Automatic context compression is enabled. Will trigger "
                f"summarization when context window exceeds "
                f"{summarize_threshold}% of the total token limit."
            )
        self.summarize_threshold = summarize_threshold

        # Set up role name and role type
        self.role_name: str = (
            getattr(self.system_message, "role_name", None) or "assistant"
        )
        self.role_type: RoleType = (
            getattr(self.system_message, "role_type", None)
            or RoleType.ASSISTANT
        )

        # Set up tools
        self._internal_tools = {
            tool.get_function_name(): tool
            for tool in [
                convert_to_function_tool(tool) for tool in (tools or [])
            ]
        }

        # Register agent with toolkits that have RegisteredAgentToolkit mixin
        if toolkits_to_register_agent:
            for toolkit in toolkits_to_register_agent:
                if isinstance(toolkit, RegisteredAgentToolkit):
                    toolkit.register_agent(self)

        self._external_tool_schemas = {
            tool_schema["function"]["name"]: tool_schema
            for tool_schema in [
                convert_to_schema(tool) for tool in (external_tools or [])
            ]
        }

        # Set up other properties
        self.terminated = False
        self.response_terminators = response_terminators or []
        self.max_iteration = max_iteration
        self.stop_event = stop_event
        self.tool_execution_timeout = tool_execution_timeout
        self.mask_tool_output = mask_tool_output
        self._tool_log_dir = (
            Path(tool_log_dir).expanduser().resolve()
            if tool_log_dir is not None
            else None
        )
        self._secure_result_store: Dict[str, Any] = {}
        self._secure_result_store_lock = threading.Lock()
        self.pause_event = pause_event
        self.prune_tool_calls_from_memory = prune_tool_calls_from_memory
        self.retry_attempts = max(1, retry_attempts)
        self.retry_delay = max(0.0, retry_delay)
        self.step_timeout = step_timeout
        self.on_request_usage = on_request_usage
        self._context_utility: Optional[ContextUtility] = None
        self._context_summary_agent: Optional["ChatAgent"] = None

        # Store whether user explicitly set stream_accumulate
        # Warning will be issued only when streaming is actually used
        self._stream_accumulate_explicit = stream_accumulate is not None
        self.stream_accumulate = (
            stream_accumulate if stream_accumulate is not None else False
        )
        self._last_tool_call_record: Optional[ToolCallingRecord] = None
        self._last_tool_call_signature: Optional[str] = None
        self.summary_window_ratio = summary_window_ratio
        self._agent_hooks: Optional[AgentHooksConfig] = agent_hooks

    @property
    def agent_hooks(self) -> Optional[AgentHooksConfig]:
        r"""Optional Agent Hooks governance configuration for this agent."""
        return self._agent_hooks

    def _registered_hook_tool_names(self) -> List[str]:
        return sorted(
            set(self._internal_tools.keys())
            | set(self._external_tool_schemas.keys())
        )

    def _open_hooks_session(
        self, *, sync_mode: bool
    ) -> Optional[_AgentHooksSession]:
        if self._agent_hooks is None:
            return None
        from camel.hooks.agent_hooks import _AgentHooksSession

        return _AgentHooksSession(
            self._agent_hooks,
            owner=self,
            agent_id=self.agent_id,
            agent_name=self.role_name,
            sync_mode=sync_mode,
            step_timeout=self.step_timeout,
        )

    def _get_or_create_context_summary_agent(self) -> "ChatAgent":
        r"""Return a governed context-summarizer sub-agent when hooks are set.

        Refuses fail-closed for host-owned configs so conversation history
        cannot bypass the host's emitter during automatic or manual summary.
        """
        if self._agent_hooks is not None and self._agent_hooks.is_host_owned:
            raise RuntimeError(
                "Context summarization is not supported with a host-owned "
                "AgentHooksConfig because the helper sub-agent cannot share "
                "the caller-owned emitter. Disable summarize_threshold or "
                "use a step-scoped/declaration config."
            )
        if self._context_summary_agent is None:
            self._context_summary_agent = ChatAgent(
                system_message=(
                    "You are a helpful assistant that summarizes "
                    "conversations"
                ),
                model=self.model_backend,
                agent_id=f"{self.agent_id}_context_summarizer",
                token_limit=self.token_limit,
                summarize_threshold=None,
                on_request_usage=self.on_request_usage,
                agent_hooks=self._agent_hooks,
            )
        else:
            self._context_summary_agent.reset()
        return self._context_summary_agent

    def reset(self):
        r"""Resets the :obj:`ChatAgent` to its initial state."""
        self.terminated = False
        self.init_messages()
        # Snapshot-clean cache is per-conversation state and must not survive
        # agent reuse (e.g. pooled workers across different tasks).
        self._tool_output_history.clear()
        with self._secure_result_store_lock:
            self._secure_result_store.clear()
        for terminator in self.response_terminators:
            terminator.reset()

    def _update_token_cache(
        self,
        usage_dict: Dict[str, Any],
        message_count: int,
    ) -> None:
        r"""Update the token count cache from LLM response usage.

        Args:
            usage_dict (Dict[str, Any]): Usage dictionary from LLM response.
            message_count (int): Number of messages sent to the LLM.
        """
        prompt_tokens = usage_dict.get("prompt_tokens", 0)
        completion_tokens = usage_dict.get("completion_tokens", 0)

        if prompt_tokens == 0:
            return

        total_tokens = prompt_tokens + completion_tokens
        context_creator = self.memory.get_context_creator()
        if hasattr(context_creator, 'set_cached_token_count'):
            context_creator.set_cached_token_count(
                total_tokens, message_count + 1
            )

    def _resolve_models(
        self,
        model: Optional[
            Union[
                BaseModelBackend,
                Tuple[str, str],
                str,
                ModelType,
                Tuple[ModelPlatformType, ModelType],
                List[BaseModelBackend],
                List[str],
                List[ModelType],
                List[Tuple[str, str]],
                List[Tuple[ModelPlatformType, ModelType]],
            ]
        ],
    ) -> Union[BaseModelBackend, List[BaseModelBackend]]:
        r"""Resolves model specifications into model backend instances.

        This method handles various input formats for model specifications and
        returns the appropriate model backend(s).

        Args:
            model: Model specification in various formats including single
                model, list of models, or model type specifications.

        Returns:
            Union[BaseModelBackend, List[BaseModelBackend]]: Resolved model
                backend(s).

        Raises:
            TypeError: If the model specification format is not supported.
        """
        if model is None:
            # Default single model if none provided
            return ModelFactory.create(
                model_platform=ModelPlatformType.DEFAULT,
                model_type=ModelType.DEFAULT,
            )
        elif isinstance(model, BaseModelBackend):
            # Already a single pre-instantiated model
            return model
        elif isinstance(model, list):
            return self._resolve_model_list(model)
        elif isinstance(model, (ModelType, str)):
            # Single string or ModelType -> use default platform
            model_platform = ModelPlatformType.DEFAULT
            model_type = model
            logger.warning(
                f"Model type '{model_type}' provided without a platform. "
                f"Using platform '{model_platform}'. Note: platform "
                "is not automatically inferred based on model type."
            )
            return ModelFactory.create(
                model_platform=model_platform,
                model_type=model_type,
            )
        elif isinstance(model, tuple) and len(model) == 2:
            # Single tuple (platform, type)
            model_platform, model_type = model  # type: ignore[assignment]
            return ModelFactory.create(
                model_platform=model_platform,
                model_type=model_type,
            )
        else:
            raise TypeError(
                f"Unsupported type for model parameter: {type(model)}"
            )

    def _resolve_model_list(
        self, model_list: list
    ) -> Union[BaseModelBackend, List[BaseModelBackend]]:
        r"""Resolves a list of model specifications into model backend
        instances.

        Args:
            model_list (list): List of model specifications in various formats.

        Returns:
            Union[BaseModelBackend, List[BaseModelBackend]]: Resolved model
                backend(s).

        Raises:
            TypeError: If the list elements format is not supported.
        """
        if not model_list:  # Handle empty list
            logger.warning(
                "Empty list provided for model, using default model."
            )
            return ModelFactory.create(
                model_platform=ModelPlatformType.DEFAULT,
                model_type=ModelType.DEFAULT,
            )
        elif isinstance(model_list[0], BaseModelBackend):
            # List of pre-instantiated models
            return model_list  # type: ignore[return-value]
        elif isinstance(model_list[0], (str, ModelType)):
            # List of strings or ModelTypes -> use default platform
            model_platform = ModelPlatformType.DEFAULT
            logger.warning(
                f"List of model types {model_list} provided without "
                f"platforms. Using platform '{model_platform}' for all. "
                "Note: platform is not automatically inferred based on "
                "model type."
            )
            resolved_models_list = []
            for model_type_item in model_list:
                resolved_models_list.append(
                    ModelFactory.create(
                        model_platform=model_platform,
                        model_type=model_type_item,  # type: ignore[arg-type]
                    )
                )
            return resolved_models_list
        elif isinstance(model_list[0], tuple) and len(model_list[0]) == 2:
            # List of tuples (platform, type)
            resolved_models_list = []
            for model_spec in model_list:
                platform, type_ = (  # type: ignore[index]
                    model_spec[0],
                    model_spec[1],
                )
                resolved_models_list.append(
                    ModelFactory.create(
                        model_platform=platform, model_type=type_
                    )
                )
            return resolved_models_list
        else:
            raise TypeError(
                "Unsupported type for list elements in model: "
                f"{type(model_list[0])}"
            )

    @property
    def system_message(self) -> Optional[BaseMessage]:
        r"""Returns the system message for the agent."""
        return self._system_message

    @property
    def tool_dict(self) -> Dict[str, FunctionTool]:
        r"""Returns a dictionary of internal tools."""
        return self._internal_tools

    @property
    def token_limit(self) -> int:
        r"""Returns the token limit for the agent's context window."""
        return self._token_limit

    @property
    def output_language(self) -> Optional[str]:
        r"""Returns the output language for the agent."""
        return self._output_language

    @output_language.setter
    def output_language(self, value: str) -> None:
        r"""Set the output language for the agent.

        Note that this will clear the message history.
        """
        self._output_language = value
        self._system_message = (
            self._generate_system_message_for_output_language()
        )
        self.init_messages()

    @property
    def memory(self) -> AgentMemory:
        r"""Returns the agent memory."""
        return self._memory

    @memory.setter
    def memory(self, value: AgentMemory) -> None:
        r"""Set the agent memory.

        When setting a new memory, the system message is automatically
        added after existing system messages, while preserving existing
        memory data.

        Args:
            value (AgentMemory): The new agent memory to use.
        """
        self._memory = value

        # Reset summary state for the new memory
        self._reset_summary_state()

        # Clear token cache for the new memory
        context_creator = self.memory.get_context_creator()
        if hasattr(context_creator, 'clear_cache'):
            context_creator.clear_cache()

        if self.system_message is None:
            return

        # Get existing records from new memory
        existing_records = self.memory.retrieve()

        # Fast path: empty memory, just write system message
        if not existing_records:
            self.memory.write_record(
                MemoryRecord(
                    message=self.system_message,
                    role_at_backend=OpenAIBackendRole.SYSTEM,
                    timestamp=time.time_ns() / 1_000_000_000,
                    agent_id=self.agent_id,
                )
            )
            return

        # Separate system messages and other messages in one pass
        existing_system_records = []
        other_records = []
        for r in existing_records:
            if r.memory_record.role_at_backend == OpenAIBackendRole.SYSTEM:
                existing_system_records.append(r.memory_record)
            else:
                other_records.append(r.memory_record)

        # Clear and rewrite in correct order
        self.memory.clear()

        # 1. Write existing system messages first
        if existing_system_records:
            self.memory.write_records(existing_system_records)

        # 2. Write current agent's system message
        self.memory.write_record(
            MemoryRecord(
                message=self.system_message,
                role_at_backend=OpenAIBackendRole.SYSTEM,
                timestamp=time.time_ns() / 1_000_000_000,
                agent_id=self.agent_id,
            )
        )

        # 3. Write other records
        if other_records:
            self.memory.write_records(other_records)

    def set_context_utility(
        self, context_utility: Optional[ContextUtility]
    ) -> None:
        r"""Set the context utility for the agent.

        This allows external components (like SingleAgentWorker) to provide
        a shared context utility instance for workflow management.

        Args:
            context_utility (ContextUtility, optional): The context utility
                to use. If None, the agent will create its own when needed.
        """
        self._context_utility = context_utility

    def _get_full_tool_schemas(self) -> List[Dict[str, Any]]:
        r"""Returns a list of tool schemas of all tools, including internal
        and external tools.
        """
        return list(self._external_tool_schemas.values()) + [
            func_tool.get_openai_tool_schema()
            for func_tool in self._internal_tools.values()
        ]

    @staticmethod
    def _serialize_tool_args(args: Dict[str, Any]) -> str:
        try:
            return json.dumps(args, ensure_ascii=False, sort_keys=True)
        except TypeError:
            return str(args)

    @classmethod
    def _build_tool_signature(
        cls, func_name: str, args: Dict[str, Any]
    ) -> str:
        args_repr = cls._serialize_tool_args(args)
        return f"{func_name}:{args_repr}"

    def _describe_tool_call(
        self, record: Optional[ToolCallingRecord]
    ) -> Optional[str]:
        if record is None:
            return None
        args_repr = self._serialize_tool_args(record.args)
        return f"Tool `{record.tool_name}` invoked with arguments {args_repr}."

    def _update_last_tool_call_state(
        self, record: Optional[ToolCallingRecord]
    ) -> None:
        """Track the most recent tool call and its identifying signature."""
        self._last_tool_call_record = record
        if record is None:
            self._last_tool_call_signature = None
            return

        args = (
            record.args
            if isinstance(record.args, dict)
            else {"_raw": record.args}
        )
        try:
            signature = self._build_tool_signature(record.tool_name, args)
        except Exception:  # pragma: no cover - defensive guard
            signature = None
        self._last_tool_call_signature = signature

    @staticmethod
    def _append_user_messages_section(
        summary_content: str, user_messages: List[str]
    ) -> str:
        section_title = "- **All User Messages**:"
        sanitized_messages: List[str] = []
        for msg in user_messages:
            if not isinstance(msg, str):
                msg = str(msg)
            cleaned = " ".join(msg.strip().splitlines())
            if cleaned:
                sanitized_messages.append(cleaned)

        bullet_block = (
            "\n".join(f"- {m}" for m in sanitized_messages)
            if sanitized_messages
            else "- None noted"
        )
        user_section = f"{section_title}\n{bullet_block}"

        summary_clean = summary_content.rstrip()
        separator = "\n\n" if summary_clean else ""
        return f"{summary_clean}{separator}{user_section}"

    def _reset_summary_state(self) -> None:
        self._summary_token_count = 0  # Total tokens in summary messages

    def _get_context_with_summarization(
        self,
    ) -> Tuple[List[OpenAIMessage], int]:
        r"""Get context and trigger summarization if needed."""
        openai_messages, num_tokens = self.memory.get_context()

        if self.summarize_threshold is None or num_tokens > self.token_limit:
            return openai_messages, num_tokens

        summary_token_count = self._summary_token_count

        if summary_token_count > self.token_limit * self.summary_window_ratio:
            logger.warning(
                f"Summary tokens ({summary_token_count}) "
                f"exceed limit, full compression."
            )
            summary = self.summarize(include_summaries=True)
            self._update_memory_with_summary(
                summary.get("summary", ""), include_summaries=True
            )
            return self.memory.get_context()

        threshold = self._calculate_next_summary_threshold()
        if num_tokens > threshold:
            logger.warning(
                f"Token count ({num_tokens}) exceed threshold "
                f"({threshold}). Triggering summarization."
            )
            summary = self.summarize(include_summaries=False)
            self._update_memory_with_summary(
                summary.get("summary", ""), include_summaries=False
            )
            return self.memory.get_context()

        return openai_messages, num_tokens

    async def _get_context_with_summarization_async(
        self,
    ) -> Tuple[List[OpenAIMessage], int]:
        r"""Async version: get context and trigger summarization if needed."""
        openai_messages, num_tokens = self.memory.get_context()

        if self.summarize_threshold is None or num_tokens > self.token_limit:
            return openai_messages, num_tokens

        summary_token_count = self._summary_token_count

        if summary_token_count > self.token_limit * self.summary_window_ratio:
            logger.warning(
                f"Summary tokens ({summary_token_count}) "
                f"exceed limit, full compression."
            )
            summary = await self.asummarize(include_summaries=True)
            self._update_memory_with_summary(
                summary.get("summary", ""), include_summaries=True
            )
            return self.memory.get_context()

        threshold = self._calculate_next_summary_threshold()
        if num_tokens > threshold:
            logger.warning(
                f"Token count ({num_tokens}) exceed threshold "
                f"({threshold}). Triggering summarization."
            )
            summary = await self.asummarize(include_summaries=False)
            self._update_memory_with_summary(
                summary.get("summary", ""), include_summaries=False
            )
            return self.memory.get_context()

        return openai_messages, num_tokens

    def _calculate_next_summary_threshold(self) -> int:
        r"""Calculate the next token threshold that should trigger
        summarization.

        The threshold calculation follows a progressive strategy:
        - First time (or after full compression):
          token_limit * (summarize_threshold / 100)
        - After progressive compression:
          (token_limit - summary_tokens) * (summarize_threshold / 100)
          + summary_tokens

        This ensures that as summaries accumulate through progressive
        compression, the threshold adapts to maintain a reasonable balance
        between context and summaries. After full compression, the threshold
        resets to the initial value to prevent frequent re-summarization.

        Returns:
            int: The token count threshold for next summarization.
        """
        if self.summarize_threshold is None:
            raise ValueError(
                "Cannot calculate summary threshold when "
                "summarize_threshold is None"
            )

        token_limit = self.token_limit
        summary_token_count = self._summary_token_count

        # First summarization: use the percentage threshold
        if summary_token_count == 0:
            threshold = int(token_limit * self.summarize_threshold / 100)
        else:
            # Subsequent summarizations: adaptive threshold
            threshold = int(
                (token_limit - summary_token_count)
                * self.summarize_threshold
                / 100
                + summary_token_count
            )

        return threshold

    def _update_memory_with_summary(
        self, summary: str, include_summaries: bool = False
    ) -> None:
        r"""Update memory with summary result.

        This method handles memory clearing and restoration of summaries based
        on whether it's a progressive or full compression.
        """

        summary_content: str = summary

        existing_summaries = []
        last_user_message: Optional[str] = None
        messages, _ = self.memory.get_context()
        for msg in messages:
            content = msg.get('content', '')
            role = msg.get('role', '')
            if role == 'user' and isinstance(content, str) and content:
                last_user_message = content
            if (
                not include_summaries
                and isinstance(content, str)
                and content.startswith('[CONTEXT_SUMMARY]')
            ):
                existing_summaries.append(msg)

        self.clear_memory(reset_summary_state=False)

        # Restore old summaries (for progressive compression)
        for old_summary in existing_summaries:
            content = old_summary.get('content', '')
            if not isinstance(content, str):
                content = str(content)
            summary_msg = BaseMessage.make_assistant_message(
                role_name="assistant", content=content
            )
            self.update_memory(summary_msg, OpenAIBackendRole.ASSISTANT)

        # Add new summary
        new_summary_msg = BaseMessage.make_assistant_message(
            role_name="assistant", content=summary_content
        )
        self.update_memory(new_summary_msg, OpenAIBackendRole.ASSISTANT)

        # Restore last user message to maintain conversation structure
        # The summary already contains all user messages, but we keep the
        # latest one so the model knows what to respond to
        if last_user_message:
            # Avoid duplicate prefix - check if already prefixed
            context_prefix = (
                "Based on the previous CONTEXT_SUMMARY, "
                "continue with my current message: "
            )
            if not last_user_message.startswith(context_prefix):
                last_user_message = f"{context_prefix}{last_user_message}"
            user_msg = BaseMessage.make_user_message(
                role_name="user",
                content=last_user_message,
            )
            self.update_memory(user_msg, OpenAIBackendRole.USER)

        # Update token count
        try:
            summary_tokens = (
                self.model_backend.token_counter.count_tokens_from_messages(
                    [{"role": "assistant", "content": summary_content}]
                )
            )

            if (
                include_summaries
            ):  # Full compression - reset and set to new summary tokens only
                self._summary_token_count = summary_tokens
                logger.info(
                    f"Full compression: Summary with {summary_tokens} tokens. "
                    f"Total summary tokens set to: {summary_tokens}"
                )
            else:  # Progressive compression - accumulate on existing count
                self._summary_token_count += summary_tokens
                logger.info(
                    f"Progressive compression: New summary "
                    f"with {summary_tokens} tokens. "
                    f"Total summary tokens: "
                    f"{self._summary_token_count}"
                )
        except Exception as e:
            logger.warning(f"Failed to count summary tokens: {e}")

    def _get_external_tool_names(self) -> Set[str]:
        r"""Returns a set of external tool names."""
        return set(self._external_tool_schemas.keys())

    def add_tool(self, tool: Union[FunctionTool, Callable]) -> None:
        r"""Add a tool to the agent."""
        new_tool = convert_to_function_tool(tool)
        self._internal_tools[new_tool.get_function_name()] = new_tool

    def add_tools(self, tools: List[Union[FunctionTool, Callable]]) -> None:
        r"""Add a list of tools to the agent."""
        for tool in tools:
            self.add_tool(tool)

    def _serialize_tool_result(self, result: Any) -> str:
        if isinstance(result, str):
            return result
        try:
            return json.dumps(result, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(result)

    def _update_traceroot_span(
        self, *, error: Optional[str] = None, **fields: Any
    ) -> None:
        r"""Keep tracing failures from interrupting the agent."""
        if traceroot.update_span is None or not traceroot.tracing_enabled():
            return
        try:
            if error is not None:
                # Failures returned as data bypass the SDK's exception handler.
                from opentelemetry import trace  # type: ignore[import]

                trace.get_current_span().set_status(
                    trace.StatusCode.ERROR, error
                )
            output = fields.get("output")
            if output is not None and not isinstance(
                output, (str, int, float)
            ):
                # The SDK can inspect private fields of custom objects,
                # including secrets nested inside a tool result.
                fields["output"] = self._serialize_tool_result(output)
            traceroot.update_span(**fields)
        except Exception:
            logger.warning("Failed to update traceroot span", exc_info=True)

    def _start_agent_trace(
        self, message: Union[BaseMessage, str], session_id: str
    ) -> None:
        if not traceroot.tracing_enabled():
            return
        try:
            traceroot.sdk.update_current_trace(session_id=session_id)
        except Exception:
            logger.warning("Failed to update traceroot session", exc_info=True)
        self._update_traceroot_span(
            input=message.content
            if isinstance(message, BaseMessage)
            else message,
            metadata=self._agent_trace_metadata(),
        )

    def _agent_trace_metadata(self) -> Dict[str, Any]:
        metadata: Dict[str, Any] = {
            "source": "camel",
            "agent_id": self.agent_id,
            "agent_type": "camel_chat_agent",
            "model_type": str(self.model_type),
        }
        # Explicit span metadata takes precedence over context attributes
        # during ingestion. Keep caller metadata and tags alongside CAMEL's.
        attributes = traceroot.context_attributes()
        caller_metadata = attributes.get("metadata")
        if caller_metadata is not None:
            if isinstance(caller_metadata, str):
                try:
                    caller_metadata = json.loads(caller_metadata)
                except ValueError:
                    pass
            metadata["metadata"] = caller_metadata
        if "tag.tags" in attributes:
            metadata["tag.tags"] = attributes["tag.tags"]
        return metadata

    def _finish_agent_trace(
        self, response: ChatAgentResponse, deltas: Optional[List[str]] = None
    ) -> None:
        if not traceroot.tracing_enabled():
            return
        if response.terminated:
            reasons = response.info.get("termination_reasons", [])
            error = None
            if "max_tokens_exceeded" in reasons:
                error = "max_tokens_exceeded"
            elif response.info.get("error"):
                error = "Model request failed"
            self._update_traceroot_span(
                metadata={
                    **self._agent_trace_metadata(),
                    "termination_reasons": reasons,
                },
                error=error,
            )
        if deltas and (
            response.info.get("partial")
            or not response.msgs
            or not response.msgs[0].content
        ):
            self._update_traceroot_span(output="".join(deltas))
        elif len(response.msgs) == 1:
            self._update_traceroot_span(output=response.msgs[0].content)
        elif response.msgs:
            self._update_traceroot_span(
                output=[msg.content for msg in response.msgs]
            )

    def _start_stream_trace(
        self, name: str, message: Union[BaseMessage, str], session_id: str
    ) -> Any:
        from opentelemetry import trace

        # use_span handles exceptions during iteration. A caller closing
        # the generator between chunks is a normal exit.
        span = trace.get_tracer(__name__).start_span(
            name,
            attributes={
                **traceroot.context_attributes(),
                "traceroot.span.type": "agent",
            },
            record_exception=False,
            set_status_on_exception=False,
        )
        with trace.use_span(span):
            self._start_agent_trace(message, session_id)
        return span

    def _trace_stream(
        self,
        stream: Generator[ChatAgentResponse, None, None],
        message: Union[BaseMessage, str],
        session_id: str,
        caller_context: "Context",
    ) -> Generator[ChatAgentResponse, None, None]:
        from opentelemetry import trace

        # Only make the agent current while advancing the iterator. The
        # caller may interleave other agents between two chunks.
        with traceroot.use_context(caller_context):
            span = self._start_stream_trace(
                "ChatAgent.step", message, session_id
            )
        deltas: List[str] = []
        last = None
        with span:
            try:
                while True:
                    with (
                        traceroot.use_context(caller_context),
                        traceroot.use_session(session_id),
                        trace.use_span(span),
                    ):
                        chunk = next(stream, None)
                        if chunk is None:
                            if last is not None:
                                self._finish_agent_trace(last, deltas)
                            return
                    last = chunk
                    if (
                        chunk.info.get("partial")
                        and not self.stream_accumulate
                        and chunk.msgs
                    ):
                        deltas.append(chunk.msgs[0].content)
                    yield chunk
            finally:
                with (
                    traceroot.use_context(caller_context),
                    traceroot.use_session(session_id),
                    trace.use_span(span),
                ):
                    stream.close()

    async def _trace_astream(
        self,
        stream: AsyncGenerator[ChatAgentResponse, None],
        message: Union[BaseMessage, str],
        session_id: str,
        caller_context: "Context",
    ) -> AsyncGenerator[ChatAgentResponse, None]:
        from opentelemetry import trace

        with traceroot.use_context(caller_context):
            span = self._start_stream_trace(
                "ChatAgent.astep", message, session_id
            )
        deltas: List[str] = []
        last = None
        with span:
            try:
                while True:
                    with (
                        traceroot.use_context(caller_context),
                        traceroot.use_session(session_id),
                        trace.use_span(span),
                    ):
                        chunk = await anext(stream, None)
                        if chunk is None:
                            if last is not None:
                                self._finish_agent_trace(last, deltas)
                            return
                    last = chunk
                    if (
                        chunk.info.get("partial")
                        and not self.stream_accumulate
                        and chunk.msgs
                    ):
                        deltas.append(chunk.msgs[0].content)
                    yield chunk
            finally:
                with (
                    traceroot.use_context(caller_context),
                    traceroot.use_session(session_id),
                    trace.use_span(span),
                ):
                    await stream.aclose()

    def _save_tool_output_log(
        self, func_name: str, content: str
    ) -> Optional[str]:
        r"""Save full tool output to a .log file when truncation occurs.

        Args:
            func_name (str): The name of the tool function.
            content (str): The full serialized tool output to persist.

        Returns:
            Optional[str]: Absolute path to the saved log file, or None when
                logging is disabled or saving failed.
        """
        log_dir = self._tool_log_dir
        if log_dir is None:
            return None

        try:
            log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            safe_func_name = re.sub(r"[^A-Za-z0-9_-]+", "_", func_name).strip(
                "_"
            )
            safe_func_name = safe_func_name[:64] or "tool"
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix=f"{safe_func_name}_",
                suffix=".log",
                dir=log_dir,
                delete=False,
            ) as log_file:
                log_file.write(content)
                log_path = Path(log_file.name)
            logger.info(
                "Full tool output for '%s' saved to: %s", func_name, log_path
            )
            return str(log_path)
        except Exception as e:
            logger.warning(
                "Failed to save tool output log for '%s': %s", func_name, e
            )
            return None

    def _truncate_tool_result(
        self, func_name: str, result: Any
    ) -> Tuple[Any, bool]:
        r"""Truncate tool result if it exceeds the maximum token limit.

        Args:
            func_name (str): The name of the tool function called.
            result (Any): The result returned by the tool execution.

        Returns:
            Tuple[Any, bool]: A tuple containing:
                - The (possibly truncated) result
                - A boolean indicating whether truncation occurred
        """
        serialized = self._serialize_tool_result(result)
        # Use summarize_threshold if set, otherwise default to 90%
        threshold_ratio = (
            min(0.9, self.summarize_threshold / 100)
            if self.summarize_threshold is not None
            else 0.9
        )
        max_tokens = int(self.token_limit * threshold_ratio)
        result_tokens = self._get_token_count(serialized)

        if result_tokens <= max_tokens:
            return result, False

        # Reserve ~100 tokens for notice, use char-based truncation directly
        target_tokens = max(max_tokens - 100, 100)
        truncated = serialized[: target_tokens * 3]

        log_ref = ""
        if self._tool_log_dir is not None:
            log_path = self._save_tool_output_log(func_name, serialized)
            log_ref = (
                f" Full output saved to: {log_path}"
                if log_path
                else " (log saving failed)"
            )

        notice = (
            f"\n\n[TRUNCATED] Tool '{func_name}' output truncated "
            f"({result_tokens} > {max_tokens} tokens). "
            f"Tool executed successfully.{log_ref}"
        )

        logger.warning(
            f"Tool '{func_name}' result truncated: "
            f"{result_tokens} -> ~{target_tokens} tokens"
        )

        return notice + truncated, True

    def _clean_snapshot_line(self, line: str) -> str:
        r"""Clean a single snapshot line by removing prefixes and references.

        This method handles snapshot lines in the format:
        - [prefix] "quoted text" [attributes] [ref=...]: description

        It preserves:
        - Quoted text content (including brackets inside quotes)
        - Description text after the colon

        It removes:
        - Line prefixes (e.g., "- button", "- tooltip", "generic:")
        - Attribute markers (e.g., [disabled], [ref=e47])
        - Lines with only element types
        - All indentation

        Args:
            line: The original line content.

        Returns:
            The cleaned line content, or empty string if line should be
            removed.
        """
        original = line.strip()
        if not original:
            return ''

        # Check if line is just an element type marker
        # (e.g., "- generic:", "button:")
        if re.match(r'^(?:-\s+)?\w+\s*:?\s*$', original):
            return ''

        # Remove element type prefix
        line = re.sub(r'^(?:-\s+)?\w+[\s:]+', '', original)

        # Remove bracket markers while preserving quoted text
        quoted_parts = []

        def save_quoted(match):
            quoted_parts.append(match.group(0))
            return f'__QUOTED_{len(quoted_parts) - 1}__'

        line = re.sub(r'"[^"]*"', save_quoted, line)
        line = re.sub(r'\s*\[[^\]]+\]\s*', ' ', line)

        for i, quoted in enumerate(quoted_parts):
            line = line.replace(f'__QUOTED_{i}__', quoted)

        # Clean up formatting
        line = re.sub(r'\s+', ' ', line).strip()
        line = re.sub(r'\s*:\s*', ': ', line)
        line = line.lstrip(': ').strip()

        return '' if not line else line

    def _clean_snapshot_content(self, content: str) -> str:
        r"""Clean snapshot content by removing prefixes, references, and
        deduplicating lines.

        This method identifies snapshot lines (containing element keywords or
        references) and cleans them while preserving non-snapshot content.
        It also handles JSON-formatted tool outputs with snapshot fields.

        Args:
            content: The original snapshot content.

        Returns:
            The cleaned content with deduplicated lines.
        """
        try:
            import json

            data = json.loads(content)
            modified = False

            def clean_json_value(obj):
                nonlocal modified
                if isinstance(obj, dict):
                    result = {}
                    for key, value in obj.items():
                        if key == 'snapshot' and isinstance(value, str):
                            try:
                                decoded_value = value.encode().decode(
                                    'unicode_escape'
                                )
                            except (UnicodeDecodeError, AttributeError):
                                decoded_value = value

                            needs_cleaning = (
                                '- ' in decoded_value
                                or '[ref=' in decoded_value
                                or any(
                                    elem + ':' in decoded_value
                                    for elem in [
                                        'generic',
                                        'img',
                                        'banner',
                                        'list',
                                        'listitem',
                                        'search',
                                        'navigation',
                                    ]
                                )
                            )

                            if needs_cleaning:
                                cleaned_snapshot = self._clean_text_snapshot(
                                    decoded_value
                                )
                                result[key] = cleaned_snapshot
                                modified = True
                            else:
                                result[key] = value
                        else:
                            result[key] = clean_json_value(value)
                    return result
                elif isinstance(obj, list):
                    return [clean_json_value(item) for item in obj]
                else:
                    return obj

            cleaned_data = clean_json_value(data)

            if modified:
                return json.dumps(cleaned_data, ensure_ascii=False, indent=4)
            else:
                return content

        except (json.JSONDecodeError, TypeError):
            return self._clean_text_snapshot(content)

    def _clean_text_snapshot(self, content: str) -> str:
        r"""Clean plain text snapshot content.

        This method:
        - Removes all indentation
        - Deletes empty lines
        - Deduplicates all lines
        - Cleans snapshot-specific markers

        Args:
            content: The original snapshot text.

        Returns:
            The cleaned content with deduplicated lines, no indentation,
            and no empty lines.
        """
        lines = content.split('\n')
        cleaned_lines = []
        seen = set()

        for line in lines:
            stripped_line = line.strip()

            if not stripped_line:
                continue

            # Skip metadata lines (like "- /url:", "- /ref:")
            if re.match(r'^-?\s*/\w+\s*:', stripped_line):
                continue

            is_snapshot_line = '[ref=' in stripped_line or re.match(
                r'^(?:-\s+)?\w+(?:[\s:]|$)', stripped_line
            )

            if is_snapshot_line:
                cleaned = self._clean_snapshot_line(stripped_line)
                if cleaned and cleaned not in seen:
                    cleaned_lines.append(cleaned)
                    seen.add(cleaned)
            else:
                if stripped_line not in seen:
                    cleaned_lines.append(stripped_line)
                    seen.add(stripped_line)

        return '\n'.join(cleaned_lines)

    def _register_tool_output_for_cache(
        self,
        func_name: str,
        tool_call_id: str,
        result_text: str,
        records: List[MemoryRecord],
    ) -> None:
        if not records:
            return

        entry = _ToolOutputHistoryEntry(
            tool_name=func_name,
            tool_call_id=tool_call_id,
            result_text=result_text,
            record_uuids=[str(record.uuid) for record in records],
            record_timestamps=[record.timestamp for record in records],
        )
        self._tool_output_history.append(entry)
        self._process_tool_output_cache()

    def _process_tool_output_cache(self) -> None:
        if not self._enable_snapshot_clean or not self._tool_output_history:
            return

        # Only clean older results; keep the latest expanded for immediate use.
        for entry in self._tool_output_history[:-1]:
            if entry.cached:
                continue
            self._clean_snapshot_in_memory(entry)

    def _clean_snapshot_in_memory(
        self, entry: _ToolOutputHistoryEntry
    ) -> None:
        if not entry.record_uuids:
            return

        # Clean snapshot markers and references from historical tool output
        result_text = entry.result_text
        if '- ' in result_text and '[ref=' in result_text:
            cleaned_result = self._clean_snapshot_content(result_text)

            # Update the message in memory storage
            timestamp = (
                entry.record_timestamps[0]
                if entry.record_timestamps
                else time.time_ns() / 1_000_000_000
            )
            cleaned_message = FunctionCallingMessage(
                role_name=self.role_name,
                role_type=self.role_type,
                meta_dict={},
                content="",
                func_name=entry.tool_name,
                result=cleaned_result,
                tool_call_id=entry.tool_call_id,
            )

            chat_history_block = getattr(
                self.memory, "_chat_history_block", None
            )
            storage = getattr(chat_history_block, "storage", None)
            if storage is None:
                return

            existing_records = storage.load()
            existing_record_uuids = {
                str(record.get("uuid"))
                for record in existing_records
                if record.get("uuid") is not None
            }
            matched_uuids = [
                record_uuid
                for record_uuid in entry.record_uuids
                if record_uuid in existing_record_uuids
            ]

            if not matched_uuids:
                # Record no longer exists in current memory (e.g. after reset).
                # Skip rewriting to avoid injecting orphan tool messages.
                entry.cached = True
                entry.record_uuids = []
                entry.record_timestamps = []
                return

            updated_records = [
                record
                for record in existing_records
                if str(record.get("uuid")) not in matched_uuids
            ]
            new_record = MemoryRecord(
                message=cleaned_message,
                role_at_backend=OpenAIBackendRole.FUNCTION,
                timestamp=timestamp,
                agent_id=self.agent_id,
            )
            updated_records.append(new_record.to_dict())
            updated_records.sort(key=lambda record: record["timestamp"])
            storage.clear()
            storage.save(updated_records)

            logger.info(
                "Cleaned snapshot in memory for tool output '%s' (%s)",
                entry.tool_name,
                entry.tool_call_id,
            )

            entry.cached = True
            entry.record_uuids = [str(new_record.uuid)]
            entry.record_timestamps = [timestamp]

    def add_external_tool(
        self, tool: Union[FunctionTool, Callable, Dict[str, Any]]
    ) -> None:
        new_tool_schema = convert_to_schema(tool)
        self._external_tool_schemas[new_tool_schema["name"]] = new_tool_schema

    def remove_tool(self, tool_name: str) -> bool:
        r"""Remove a tool from the agent by name.

        Args:
            tool_name (str): The name of the tool to remove.

        Returns:
            bool: Whether the tool was successfully removed.
        """
        if tool_name in self._internal_tools:
            del self._internal_tools[tool_name]
            return True
        return False

    def remove_tools(self, tool_names: List[str]) -> None:
        r"""Remove a list of tools from the agent by name."""
        for tool_name in tool_names:
            self.remove_tool(tool_name)

    def remove_external_tool(self, tool_name: str) -> bool:
        r"""Remove an external tool from the agent by name.

        Args:
            tool_name (str): The name of the tool to remove.

        Returns:
            bool: Whether the tool was successfully removed.
        """
        if tool_name in self._external_tool_schemas:
            del self._external_tool_schemas[tool_name]
            return True
        return False

    def update_memory(
        self,
        message: BaseMessage,
        role: OpenAIBackendRole,
        timestamp: Optional[float] = None,
        return_records: bool = False,
    ) -> Optional[List[MemoryRecord]]:
        r"""Updates the agent memory with a new message.

        Args:
            message (BaseMessage): The new message to add to the stored
                messages.
            role (OpenAIBackendRole): The backend role type.
            timestamp (Optional[float], optional): Custom timestamp for the
                memory record. If `None`, the current time will be used.
                (default: :obj:`None`)
            return_records (bool, optional): When ``True`` the method returns
                the list of MemoryRecord objects written to memory.
                (default: :obj:`False`)

        Returns:
            Optional[List[MemoryRecord]]: The records that were written when
            ``return_records`` is ``True``; otherwise ``None``.
        """
        record = MemoryRecord(
            message=message,
            role_at_backend=role,
            timestamp=timestamp
            if timestamp is not None
            else time.time_ns() / 1_000_000_000,  # Nanosecond precision
            agent_id=self.agent_id,
        )
        self.memory.write_record(record)

        if return_records:
            return [record]
        return None

    def load_memory(self, memory: AgentMemory) -> None:
        r"""Load the provided memory into the agent.

        Args:
            memory (AgentMemory): The memory to load into the agent.

        Returns:
            None
        """

        for context_record in memory.retrieve():
            self.memory.write_record(context_record.memory_record)
        logger.info(f"Memory loaded from {memory}")

    def load_memory_from_path(self, path: str) -> None:
        r"""Loads memory records from a JSON file filtered by this agent's ID.

        Args:
            path (str): The file path to a JSON memory file that uses
                JsonStorage.

        Raises:
            ValueError: If no matching records for the agent_id are found
                (optional check; commented out below).
        """
        json_store = JsonStorage(Path(path))
        all_records = json_store.load()

        if not all_records:
            raise ValueError(
                f"No records found for agent_id={self.agent_id} in {path}"
            )

        for record_dict in all_records:
            # Validate the record dictionary before conversion
            required_keys = ['message', 'role_at_backend', 'agent_id']
            if not all(key in record_dict for key in required_keys):
                logger.warning(
                    f"Skipping invalid record: missing required "
                    f"keys in {record_dict}"
                )
                continue

            # Validate message structure in the record
            if (
                not isinstance(record_dict['message'], dict)
                or '__class__' not in record_dict['message']
            ):
                logger.warning(
                    f"Skipping invalid record: malformed message "
                    f"structure in {record_dict}"
                )
                continue

            try:
                record = MemoryRecord.from_dict(record_dict)
                self.memory.write_records([record])
            except Exception as e:
                logger.warning(
                    f"Error converting record to MemoryRecord: {e}. "
                    f"Record: {record_dict}"
                )
        logger.info(f"Memory loaded from {path}")

    def save_memory(self, path: str) -> None:
        r"""Retrieves the current conversation data from memory and writes it
        into a JSON file using JsonStorage.

        Args:
            path (str): Target file path to store JSON data.
        """
        json_store = JsonStorage(Path(path))
        context_records = self.memory.retrieve()
        to_save = [cr.memory_record.to_dict() for cr in context_records]
        json_store.save(to_save)
        logger.info(f"Memory saved to {path}")

    def summarize(
        self,
        filename: Optional[str] = None,
        summary_prompt: Optional[str] = None,
        response_format: Optional[Type[BaseModel]] = None,
        working_directory: Optional[Union[str, Path]] = None,
        include_summaries: bool = False,
        add_user_messages: bool = True,
    ) -> Dict[str, Any]:
        r"""Summarize the agent's current conversation context and persist it
        to a markdown file.

        .. deprecated:: 0.2.80
            Use :meth:`asummarize` for async/await support and better
            performance in parallel summarization workflows.

        Args:
            filename (Optional[str]): The base filename (without extension) to
                use for the markdown file. Defaults to a timestamped name when
                not provided.
            summary_prompt (Optional[str]): Custom prompt for the summarizer.
                When omitted, a default prompt highlighting key decisions,
                action items, and open questions is used.
            response_format (Optional[Type[BaseModel]]): A Pydantic model
                defining the expected structure of the response. If provided,
                the summary will be generated as structured output and included
                in the result.
            include_summaries (bool): Whether to include previously generated
                summaries in the content to be summarized. If False (default),
                only non-summary messages will be summarized. If True, all
                messages including previous summaries will be summarized
                (full compression). (default: :obj:`False`)
            working_directory (Optional[str|Path]): Optional directory to save
                the markdown summary file. If provided, overrides the default
                directory used by ContextUtility.
            add_user_messages (bool): Whether add user messages to summary.
                (default: :obj:`True`)
        Returns:
            Dict[str, Any]: A dictionary containing the summary text, file
                path, status message, and optionally structured_summary if
                response_format was provided.

        See Also:
            :meth:`asummarize`: Async version for non-blocking LLM calls.
        """

        warnings.warn(
            "summarize() is synchronous. Consider using asummarize() "
            "for async/await support and better performance.",
            DeprecationWarning,
            stacklevel=2,
        )

        result: Dict[str, Any] = {
            "summary": "",
            "file_path": None,
            "status": "",
        }

        try:
            # Use external context if set, otherwise create local one
            if self._context_utility is None:
                if working_directory is not None:
                    self._context_utility = ContextUtility(
                        working_directory=str(working_directory)
                    )
                else:
                    self._context_utility = ContextUtility()
            context_util = self._context_utility

            # Get conversation directly from agent's memory
            messages, _ = self.memory.get_context()

            if not messages:
                status_message = (
                    "No conversation context available to summarize."
                )
                result["status"] = status_message
                return result

            # build conversation text using shared helper
            conversation_text, user_messages = (
                self._build_conversation_text_from_messages(
                    messages, include_summaries
                )
            )

            if not conversation_text:
                status_message = (
                    "Conversation context is empty; skipping summary."
                )
                result["status"] = status_message
                return result

            summary_agent = self._get_or_create_context_summary_agent()

            if summary_prompt:
                prompt_text = (
                    f"{summary_prompt.rstrip()}\n\n"
                    f"AGENT CONVERSATION TO BE SUMMARIZED:\n"
                    f"{conversation_text}"
                )
            else:
                prompt_text = build_default_summary_prompt(conversation_text)

            try:
                # Use structured output if response_format is provided
                if response_format:
                    response = summary_agent.step(
                        prompt_text, response_format=response_format
                    )
                else:
                    response = summary_agent.step(prompt_text)
            except Exception as step_exc:
                if self._agent_hooks is not None:
                    from camel.hooks.agent_hooks import (
                        is_agent_hooks_exception,
                    )

                    if is_agent_hooks_exception(step_exc):
                        raise
                error_message = (
                    f"Failed to generate summary using model: {step_exc}"
                )
                logger.error(error_message)
                result["status"] = error_message
                return result

            if not response.msgs:
                status_message = (
                    "Failed to generate summary from model response."
                )
                result["status"] = status_message
                return result

            summary_content = response.msgs[-1].content.strip()
            if not summary_content:
                status_message = "Generated summary is empty."
                result["status"] = status_message
                return result

            # handle structured output if response_format was provided
            structured_output = None
            if response_format and response.msgs[-1].parsed:
                structured_output = response.msgs[-1].parsed

            # determine filename: use provided filename, or extract from
            # structured output, or generate timestamp
            if filename:
                base_filename = filename
            elif structured_output and hasattr(
                structured_output, 'task_title'
            ):
                # use task_title from structured output for filename
                task_title = structured_output.task_title
                clean_title = ContextUtility.sanitize_workflow_filename(
                    task_title
                )
                base_filename = (
                    f"{clean_title}_workflow" if clean_title else "workflow"
                )
            else:
                base_filename = f"context_summary_{datetime.now().strftime('%Y%m%d_%H%M%S')}"  # noqa: E501

            base_filename = Path(base_filename).with_suffix("").name

            metadata = context_util.get_session_metadata()
            metadata.update(
                {
                    "agent_id": self.agent_id,
                    "message_count": len(messages),
                }
            )

            # convert structured output to custom markdown if present
            if structured_output:
                # convert structured output to custom markdown
                # exclude operation_mode and target_workflow_filename
                # if present (used for workflow save logic, not persisted)
                exclude_fields = []
                if hasattr(structured_output, 'operation_mode'):
                    exclude_fields.append('operation_mode')
                if hasattr(structured_output, 'target_workflow_filename'):
                    exclude_fields.append('target_workflow_filename')

                summary_content = context_util.structured_output_to_markdown(
                    structured_data=structured_output,
                    metadata=metadata,
                    exclude_fields=exclude_fields if exclude_fields else None,
                )
            if add_user_messages:
                summary_content = self._append_user_messages_section(
                    summary_content, user_messages
                )

            # Save the markdown (either custom structured or default)
            save_status = context_util.save_markdown_file(
                base_filename,
                summary_content,
                title="Conversation Summary"
                if not structured_output
                else None,
                metadata=metadata if not structured_output else None,
            )

            file_path = (
                context_util.get_working_directory() / f"{base_filename}.md"
            )
            summary_content = (
                f"[CONTEXT_SUMMARY] The following is a summary of our "
                f"conversation from a previous session: {summary_content}"
            )
            # Prepare result dictionary
            result_dict = {
                "summary": summary_content,
                "file_path": str(file_path),
                "status": save_status,
                "structured_summary": structured_output,
            }

            result.update(result_dict)
            logger.info("Conversation summary saved to %s", file_path)
            return result

        except Exception as exc:
            if self._agent_hooks is not None:
                from camel.hooks.agent_hooks import is_agent_hooks_exception

                if is_agent_hooks_exception(exc) or (
                    isinstance(exc, RuntimeError)
                    and "host-owned AgentHooksConfig" in str(exc)
                ):
                    raise
            error_message = f"Failed to summarize conversation context: {exc}"
            logger.error(error_message)
            result["status"] = error_message
            return result

    def _build_conversation_text_from_messages(
        self,
        messages: List[Any],
        include_summaries: bool = False,
    ) -> tuple[str, List[str]]:
        r"""Build conversation text from messages for summarization.

        This is a shared helper method that converts messages to a formatted
        conversation text string, handling tool calls, tool results, and
        regular messages.

        Args:
            messages (List[Any]): List of messages to convert.
            include_summaries (bool): Whether to include messages starting
                with [CONTEXT_SUMMARY]. (default: :obj:`False`)

        Returns:
            tuple[str, List[str]]: A tuple containing:
                - Formatted conversation text
                - List of user messages extracted from the conversation
        """
        # Convert messages to conversation text
        conversation_lines = []
        user_messages: List[str] = []
        for message in messages:
            role = message.get('role', 'unknown')
            content = message.get('content', '')

            # Skip summary messages if include_summaries is False
            if not include_summaries and isinstance(content, str):
                # Check if this is a summary message by looking for marker
                if content.startswith('[CONTEXT_SUMMARY]'):
                    continue

            # Handle tool call messages (assistant calling tools)
            tool_calls = message.get('tool_calls')
            if tool_calls and isinstance(tool_calls, (list, tuple)):
                for tool_call in tool_calls:
                    # Handle both dict and object formats
                    if isinstance(tool_call, dict):
                        func_name = tool_call.get('function', {}).get(
                            'name', 'unknown_tool'
                        )
                        func_args_str = tool_call.get('function', {}).get(
                            'arguments', '{}'
                        )
                    else:
                        # Handle object format (Pydantic or similar)
                        func_name = getattr(
                            getattr(tool_call, 'function', None),
                            'name',
                            'unknown_tool',
                        )
                        func_args_str = getattr(
                            getattr(tool_call, 'function', None),
                            'arguments',
                            '{}',
                        )

                    # Parse and format arguments for readability
                    try:
                        import json

                        args_dict = json.loads(func_args_str)
                        args_formatted = ', '.join(
                            f"{k}={v}" for k, v in args_dict.items()
                        )
                    except (json.JSONDecodeError, ValueError, TypeError):
                        args_formatted = func_args_str

                    conversation_lines.append(
                        f"[TOOL CALL] {func_name}({args_formatted})"
                    )

            # Handle tool response messages
            elif role == 'tool':
                tool_name = message.get('name', 'unknown_tool')
                if not content:
                    content = str(message.get('content', ''))
                conversation_lines.append(
                    f"[TOOL RESULT] {tool_name} → {content}"
                )

            # Handle regular content messages (user/assistant/system)
            elif content:
                content = str(content)
                if role == 'user':
                    user_messages.append(content)
                conversation_lines.append(f"{role}: {content}")

        return "\n".join(conversation_lines).strip(), user_messages

    async def generate_workflow_summary_async(
        self,
        summary_prompt: Optional[str] = None,
        response_format: Optional[Type[BaseModel]] = None,
        include_summaries: bool = False,
        conversation_accumulator: Optional['ChatAgent'] = None,
    ) -> Dict[str, Any]:
        r"""Generate a workflow summary without saving to disk.

        This method generates a workflow summary by calling a dedicated
        summarizer agent. It does NOT save to disk - only generates the
        summary content and structured output. Use this when you need to
        inspect the summary (e.g., extract agent_title) before determining
        where to save it.

        Args:
            summary_prompt (Optional[str]): Custom prompt for the summarizer.
            response_format (Optional[Type[BaseModel]]): A Pydantic model
                defining the expected structure (e.g., WorkflowSummary).
            include_summaries (bool): Whether to include previously generated
                summaries. (default: :obj:`False`)
            conversation_accumulator (Optional[ChatAgent]): An optional agent
                that holds accumulated conversation history. If provided,
                memory will be retrieved from this agent instead of self.
                (default: :obj:`None`)

        Returns:
            Dict[str, Any]: Result dictionary with:
                - structured_summary: Pydantic model instance
                - summary_content: Raw text content
                - status: "success" or error message

        """
        result: Dict[str, Any] = {
            "structured_summary": None,
            "summary_content": "",
            "status": "",
        }

        try:
            # get conversation from accumulator or self
            source_agent = (
                conversation_accumulator if conversation_accumulator else self
            )
            messages, _ = source_agent.memory.get_context()

            if not messages:
                result["status"] = "No conversation context available"
                return result

            # build conversation text using shared helper
            conversation_text, _ = self._build_conversation_text_from_messages(
                messages, include_summaries
            )

            if not conversation_text:
                result["status"] = "Conversation context is empty"
                return result

            # create or reuse governed summarizer agent
            summary_agent = self._get_or_create_context_summary_agent()

            # prepare prompt
            if summary_prompt:
                prompt_text = (
                    f"{summary_prompt.rstrip()}\n\n"
                    f"AGENT CONVERSATION TO BE SUMMARIZED:\n"
                    f"{conversation_text}"
                )
            else:
                prompt_text = build_default_summary_prompt(conversation_text)

            # call summarizer agent
            if response_format:
                response = await summary_agent.astep(
                    prompt_text, response_format=response_format
                )
            else:
                response = await summary_agent.astep(prompt_text)

            # handle streaming response
            if isinstance(response, AsyncStreamingChatAgentResponse):
                response = await response

            if not response.msgs:
                result["status"] = "Failed to generate summary"
                return result

            summary_content = response.msgs[-1].content.strip()
            structured_output = None
            if response_format and response.msgs[-1].parsed:
                structured_output = response.msgs[-1].parsed

            result.update(
                {
                    "structured_summary": structured_output,
                    "summary_content": summary_content,
                    "status": "success",
                }
            )
            return result

        except Exception as exc:
            if self._agent_hooks is not None:
                from camel.hooks.agent_hooks import is_agent_hooks_exception

                if is_agent_hooks_exception(exc) or (
                    isinstance(exc, RuntimeError)
                    and "host-owned AgentHooksConfig" in str(exc)
                ):
                    raise
            error_message = f"Failed to generate summary: {exc}"
            logger.error(error_message)
            result["status"] = error_message
            return result

    async def asummarize(
        self,
        filename: Optional[str] = None,
        summary_prompt: Optional[str] = None,
        response_format: Optional[Type[BaseModel]] = None,
        working_directory: Optional[Union[str, Path]] = None,
        include_summaries: bool = False,
        add_user_messages: bool = True,
    ) -> Dict[str, Any]:
        r"""Asynchronously summarize the agent's current conversation context
        and persist it to a markdown file.

        This is the async version of summarize() that uses astep() for
        non-blocking LLM calls, enabling parallel summarization of multiple
        agents.

        Args:
            filename (Optional[str]): The base filename (without extension) to
                use for the markdown file. Defaults to a timestamped name when
                not provided.
            summary_prompt (Optional[str]): Custom prompt for the summarizer.
                When omitted, a default prompt highlighting key decisions,
                action items, and open questions is used.
            response_format (Optional[Type[BaseModel]]): A Pydantic model
                defining the expected structure of the response. If provided,
                the summary will be generated as structured output and included
                in the result.
            working_directory (Optional[str|Path]): Optional directory to save
                the markdown summary file. If provided, overrides the default
                directory used by ContextUtility.
            include_summaries (bool): Whether to include previously generated
                summaries in the content to be summarized. If False (default),
                only non-summary messages will be summarized. If True, all
                messages including previous summaries will be summarized
                (full compression). (default: :obj:`False`)
            add_user_messages (bool): Whether add user messages to summary.
                (default: :obj:`True`)

        Returns:
            Dict[str, Any]: A dictionary containing the summary text, file
                path, status message, and optionally structured_summary if
                response_format was provided.
        """

        result: Dict[str, Any] = {
            "summary": "",
            "file_path": None,
            "status": "",
        }

        try:
            # Use external context if set, otherwise create local one
            if self._context_utility is None:
                if working_directory is not None:
                    self._context_utility = ContextUtility(
                        working_directory=str(working_directory)
                    )
                else:
                    self._context_utility = ContextUtility()
            context_util = self._context_utility

            # Get conversation directly from agent's memory
            messages, _ = self.memory.get_context()

            if not messages:
                status_message = (
                    "No conversation context available to summarize."
                )
                result["status"] = status_message
                return result

            # build conversation text using shared helper
            conversation_text, user_messages = (
                self._build_conversation_text_from_messages(
                    messages, include_summaries
                )
            )

            if not conversation_text:
                status_message = (
                    "Conversation context is empty; skipping summary."
                )
                result["status"] = status_message
                return result

            summary_agent = self._get_or_create_context_summary_agent()

            if summary_prompt:
                prompt_text = (
                    f"{summary_prompt.rstrip()}\n\n"
                    f"AGENT CONVERSATION TO BE SUMMARIZED:\n"
                    f"{conversation_text}"
                )
            else:
                prompt_text = build_default_summary_prompt(conversation_text)

            try:
                # Use structured output if response_format is provided
                if response_format:
                    response = await summary_agent.astep(
                        prompt_text, response_format=response_format
                    )
                else:
                    response = await summary_agent.astep(prompt_text)

                # Handle streaming response
                if isinstance(response, AsyncStreamingChatAgentResponse):
                    # Collect final response
                    final_response = await response
                    response = final_response

            except Exception as step_exc:
                if self._agent_hooks is not None:
                    from camel.hooks.agent_hooks import (
                        is_agent_hooks_exception,
                    )

                    if is_agent_hooks_exception(step_exc):
                        raise
                error_message = (
                    f"Failed to generate summary using model: {step_exc}"
                )
                logger.error(error_message)
                result["status"] = error_message
                return result

            if not response.msgs:
                status_message = (
                    "Failed to generate summary from model response."
                )
                result["status"] = status_message
                return result

            summary_content = response.msgs[-1].content.strip()
            if not summary_content:
                status_message = "Generated summary is empty."
                result["status"] = status_message
                return result

            # handle structured output if response_format was provided
            structured_output = None
            if response_format and response.msgs[-1].parsed:
                structured_output = response.msgs[-1].parsed

            # determine filename: use provided filename, or extract from
            # structured output, or generate timestamp
            if filename:
                base_filename = filename
            elif structured_output and hasattr(
                structured_output, 'task_title'
            ):
                # use task_title from structured output for filename
                task_title = structured_output.task_title
                clean_title = ContextUtility.sanitize_workflow_filename(
                    task_title
                )
                base_filename = (
                    f"{clean_title}_workflow" if clean_title else "workflow"
                )
            else:
                base_filename = f"context_summary_{datetime.now().strftime('%Y%m%d_%H%M%S')}"  # noqa: E501

            base_filename = Path(base_filename).with_suffix("").name

            metadata = context_util.get_session_metadata()
            metadata.update(
                {
                    "agent_id": self.agent_id,
                    "message_count": len(messages),
                }
            )

            # convert structured output to custom markdown if present
            if structured_output:
                # convert structured output to custom markdown
                # exclude operation_mode and target_workflow_filename
                # if present (used for workflow save logic, not persisted)
                exclude_fields = []
                if hasattr(structured_output, 'operation_mode'):
                    exclude_fields.append('operation_mode')
                if hasattr(structured_output, 'target_workflow_filename'):
                    exclude_fields.append('target_workflow_filename')

                summary_content = context_util.structured_output_to_markdown(
                    structured_data=structured_output,
                    metadata=metadata,
                    exclude_fields=exclude_fields if exclude_fields else None,
                )
            if add_user_messages:
                summary_content = self._append_user_messages_section(
                    summary_content, user_messages
                )

            # Save the markdown (either custom structured or default)
            save_status = context_util.save_markdown_file(
                base_filename,
                summary_content,
                title="Conversation Summary"
                if not structured_output
                else None,
                metadata=metadata if not structured_output else None,
            )

            file_path = (
                context_util.get_working_directory() / f"{base_filename}.md"
            )

            summary_content = (
                f"[CONTEXT_SUMMARY] The following is a summary of our "
                f"conversation from a previous session: {summary_content}"
            )

            # Prepare result dictionary
            result_dict = {
                "summary": summary_content,
                "file_path": str(file_path),
                "status": save_status,
                "structured_summary": structured_output,
            }

            result.update(result_dict)
            logger.info("Conversation summary saved to %s", file_path)
            return result

        except Exception as exc:
            if self._agent_hooks is not None:
                from camel.hooks.agent_hooks import is_agent_hooks_exception

                if is_agent_hooks_exception(exc) or (
                    isinstance(exc, RuntimeError)
                    and "host-owned AgentHooksConfig" in str(exc)
                ):
                    raise
            error_message = f"Failed to summarize conversation context: {exc}"
            logger.error(error_message)
            result["status"] = error_message
            return result

    def clear_memory(self, reset_summary_state: bool = True):
        r"""Clear the agent's memory and reset to initial state.

        Args:
            reset_summary_state (bool): Whether to reset the summary token
                count. Set to False when preserving summary state during
                summarization. Defaults to True for full memory clearing.
        """
        self.memory.clear()

        if reset_summary_state:
            self._reset_summary_state()

        # Reset token cache when memory is cleared
        context_creator = self.memory.get_context_creator()
        if hasattr(context_creator, 'clear_cache'):
            context_creator.clear_cache()

        if self.system_message is not None:
            self.memory.write_record(
                MemoryRecord(
                    message=self.system_message,
                    role_at_backend=OpenAIBackendRole.SYSTEM,
                    timestamp=time.time_ns() / 1_000_000_000,
                    agent_id=self.agent_id,
                )
            )

    def _generate_system_message_for_output_language(
        self,
    ) -> Optional[BaseMessage]:
        r"""Generate a new system message with the output language prompt.

        The output language determines the language in which the output text
        should be generated.

        Returns:
            BaseMessage: The new system message.
        """
        if not self._output_language:
            return self._original_system_message

        language_prompt = (
            "\nRegardless of the input language, "
            f"you must output text in {self._output_language}."
        )

        if self._original_system_message is not None:
            content = self._original_system_message.content + language_prompt
            return self._original_system_message.create_new_instance(content)
        else:
            return BaseMessage.make_system_message(language_prompt)

    def init_messages(self) -> None:
        r"""Initializes the stored messages list with the current system
        message.
        """
        self.clear_memory()

    def update_system_message(
        self,
        system_message: Union[BaseMessage, str],
        reset_memory: bool = True,
    ) -> None:
        r"""Update the system message.
        It will reset conversation with new system message.

        Args:
            system_message (Union[BaseMessage, str]): The new system message.
                Can be either a BaseMessage object or a string.
                If a string is provided, it will be converted
                into a BaseMessage object.
            reset_memory (bool):
                Whether to reinitialize conversation messages after updating
                the system message. Defaults to True.
        """
        if system_message is None:
            raise ValueError("system_message is required and cannot be None. ")
        self._original_system_message = (
            BaseMessage.make_system_message(system_message)
            if isinstance(system_message, str)
            else system_message
        )
        self._system_message = (
            self._generate_system_message_for_output_language()
        )
        if reset_memory:
            self.init_messages()

    def append_to_system_message(
        self, content: str, reset_memory: bool = True
    ) -> None:
        """Append additional context to existing system message.

        Args:
            content (str): The additional system message.
            reset_memory (bool):
                Whether to reinitialize conversation messages after appending
                additional context. Defaults to True.
        """
        original_content = (
            self._original_system_message.content
            if self._original_system_message
            else ""
        )
        new_system_message = original_content + '\n' + content
        self._original_system_message = BaseMessage.make_system_message(
            new_system_message
        )
        self._system_message = (
            self._generate_system_message_for_output_language()
        )
        if reset_memory:
            self.init_messages()

    def reset_to_original_system_message(self) -> None:
        r"""Reset system message to original, removing any appended context.

        This method reverts the agent's system message back to its original
        state, removing any workflow context or other modifications that may
        have been appended. Useful for resetting agent state in multi-turn
        scenarios.
        """
        self._system_message = self._original_system_message
        self.init_messages()

    def record_message(self, message: BaseMessage) -> None:
        r"""Records the externally provided message into the agent memory as if
        it were an answer of the :obj:`ChatAgent` from the backend. Currently,
        the choice of the critic is submitted with this method.

        Args:
            message (BaseMessage): An external message to be recorded in the
                memory.
        """
        self.update_memory(message, OpenAIBackendRole.ASSISTANT)

    def _try_format_message(
        self, message: BaseMessage, response_format: Type[BaseModel]
    ) -> bool:
        r"""Try to format the message if needed.

        Returns:
            bool: Whether the message is formatted successfully (or no format
                is needed).
        """
        if message.parsed:
            return True

        try:
            message.parsed = response_format.model_validate_json(
                message.content
            )
            return True
        except ValidationError:
            return False

    def _check_tools_strict_compatibility(self) -> bool:
        r"""Check if all tools are compatible with OpenAI strict mode.

        Returns:
            bool: True if all tools are strict mode compatible,
                False otherwise.
        """
        tool_schemas = self._get_full_tool_schemas()
        for schema in tool_schemas:
            if not schema.get("function", {}).get("strict", True):
                return False
        return True

    def _convert_response_format_to_prompt(
        self, response_format: Type[BaseModel]
    ) -> str:
        r"""Convert a Pydantic response format to a prompt instruction.

        Args:
            response_format (Type[BaseModel]): The Pydantic model class.

        Returns:
            str: A prompt instruction requesting the specific format.
        """
        try:
            # Get the JSON schema from the Pydantic model
            schema = response_format.model_json_schema()

            # Create a prompt based on the schema
            format_instruction = (
                "\n\nPlease respond in the following JSON format:\n{\n"
            )

            properties = schema.get("properties", {})
            for field_name, field_info in properties.items():
                field_type = field_info.get("type", "string")
                description = field_info.get("description", "")

                if field_type == "array":
                    format_instruction += (
                        f'    "{field_name}": ["array of values"]'
                    )
                elif field_type == "object":
                    format_instruction += f'    "{field_name}": {{"object"}}'
                elif field_type == "boolean":
                    format_instruction += f'    "{field_name}": true'
                elif field_type == "number":
                    format_instruction += f'    "{field_name}": 0'
                else:
                    format_instruction += f'    "{field_name}": "string value"'

                if description:
                    format_instruction += f'  // {description}'

                # Add comma if not the last item
                if field_name != list(properties.keys())[-1]:
                    format_instruction += ","
                format_instruction += "\n"

            format_instruction += "}"
            return format_instruction

        except Exception as e:
            logger.warning(
                f"Failed to convert response_format to prompt: {e}. "
                f"Using generic format instruction."
            )
            return (
                "\n\nPlease respond in a structured JSON format "
                "that matches the requested schema."
            )

    def _handle_response_format_with_non_strict_tools(
        self,
        input_message: Union[BaseMessage, str],
        response_format: Optional[Type[BaseModel]] = None,
    ) -> Tuple[Union[BaseMessage, str], Optional[Type[BaseModel]], bool]:
        r"""Handle response format when tools are not strict mode compatible.

        Args:
            input_message: The original input message.
            response_format: The requested response format.

        Returns:
            Tuple: (modified_message, modified_response_format,
                   used_prompt_formatting)
        """
        if response_format is None:
            return input_message, response_format, False

        # Check if tools are strict mode compatible
        if (
            self._check_tools_strict_compatibility()
            or self.model_backend.supports_tool_response_format
        ):
            return input_message, response_format, False

        # Tools are not strict compatible, convert to prompt
        logger.info(
            "Non-strict tools detected. Converting response_format to "
            "prompt-based formatting."
        )

        format_prompt = self._convert_response_format_to_prompt(
            response_format
        )

        # Modify the message to include format instruction
        modified_message: Union[BaseMessage, str]
        if isinstance(input_message, str):
            modified_message = input_message + format_prompt
        else:
            modified_message = input_message.create_new_instance(
                input_message.content + format_prompt
            )

        # Return None for response_format to avoid strict mode conflicts
        # and True to indicate we used prompt formatting
        return modified_message, None, True

    def _is_called_from_registered_toolkit(self) -> bool:
        r"""Check if current step/astep call originates from a
        RegisteredAgentToolkit.

        This method uses stack inspection to detect if the current call
        is originating from a toolkit that inherits from
        RegisteredAgentToolkit. When detected, tools should be disabled to
        prevent recursive calls.

        Returns:
            bool: True if called from a RegisteredAgentToolkit, False otherwise
        """
        from camel.toolkits.base import RegisteredAgentToolkit

        try:
            for frame_info in inspect.stack():
                frame_locals = frame_info.frame.f_locals
                if 'self' in frame_locals:
                    caller_self = frame_locals['self']
                    if isinstance(caller_self, RegisteredAgentToolkit):
                        return True

        except Exception:
            return False

        return False

    def _apply_prompt_based_parsing(
        self,
        response: ModelResponse,
        original_response_format: Type[BaseModel],
    ) -> None:
        r"""Apply manual parsing when using prompt-based formatting.

        Args:
            response: The model response to parse.
            original_response_format: The original response format class.
        """
        for message in response.output_messages:
            if message.content:
                try:
                    # Try to extract JSON from the response content
                    import json

                    from pydantic import ValidationError

                    # Try to find JSON in the content
                    content = message.content.strip()

                    # Try direct parsing first
                    try:
                        parsed_json = json.loads(content)
                        message.parsed = (
                            original_response_format.model_validate(
                                parsed_json
                            )
                        )
                        continue
                    except (json.JSONDecodeError, ValidationError):
                        pass

                    # Try to extract JSON from text
                    json_pattern = r'\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}'
                    json_matches = re.findall(json_pattern, content, re.DOTALL)

                    for json_str in json_matches:
                        try:
                            parsed_json = json.loads(json_str)
                            message.parsed = (
                                original_response_format.model_validate(
                                    parsed_json
                                )
                            )
                            # Update content to just the JSON for consistency
                            message.content = json.dumps(parsed_json)
                            break
                        except (json.JSONDecodeError, ValidationError):
                            continue

                    if not message.parsed:
                        logger.warning(
                            f"Failed to parse JSON from response: {content}"
                        )

                except Exception as e:
                    logger.warning(f"Error during prompt-based parsing: {e}")

    def _format_response_if_needed(
        self,
        response: ModelResponse,
        response_format: Optional[Type[BaseModel]] = None,
    ) -> None:
        r"""Format the response if needed.

        This function won't format the response under the following cases:
        1. The response format is None (not provided)
        2. The response is empty
        """
        if response_format is None:
            return

        for message in response.output_messages:
            if self._try_format_message(message, response_format):
                continue

            prompt = SIMPLE_FORMAT_PROMPT.format(content=message.content)
            openai_message: OpenAIMessage = {"role": "user", "content": prompt}
            # Explicitly set the tools to empty list to avoid calling tools
            response = self._get_model_response(
                openai_messages=[openai_message],
                response_format=response_format,
                tool_schemas=[],
                prev_num_openai_messages=0,
            )
            message.content = response.output_messages[0].content
            if not self._try_format_message(message, response_format):
                logger.warning(f"Failed to parse response: {message.content}")
                logger.warning(
                    "To improve reliability, consider using models "
                    "that are better equipped to handle structured output"
                )

    async def _aformat_response_if_needed(
        self,
        response: ModelResponse,
        response_format: Optional[Type[BaseModel]] = None,
    ) -> None:
        r"""Format the response if needed."""

        if response_format is None:
            return

        for message in response.output_messages:
            self._try_format_message(message, response_format)
            if message.parsed:
                continue

            prompt = SIMPLE_FORMAT_PROMPT.format(content=message.content)
            openai_message: OpenAIMessage = {"role": "user", "content": prompt}
            response = await self._aget_model_response(
                openai_messages=[openai_message],
                response_format=response_format,
                tool_schemas=[],
                prev_num_openai_messages=0,
            )
            message.content = response.output_messages[0].content
            self._try_format_message(message, response_format)

    @observe()
    def step(
        self,
        input_message: Union[BaseMessage, str],
        response_format: Optional[Type[BaseModel]] = None,
    ) -> Union[ChatAgentResponse, StreamingChatAgentResponse]:
        r"""Executes a single step in the chat session, generating a response
        to the input message.

        Args:
            input_message (Union[BaseMessage, str]): The input message for the
                agent. If provided as a BaseMessage, the `role` is adjusted to
                `user` to indicate an external message.
            response_format (Optional[Type[BaseModel]], optional): A Pydantic
                model defining the expected structure of the response. Used to
                generate a structured response if provided. (default:
                :obj:`None`)

        Returns:
            Union[ChatAgentResponse, StreamingChatAgentResponse]: If stream is
                False, returns a ChatAgentResponse. If stream is True, returns
                a StreamingChatAgentResponse that behaves like
                ChatAgentResponse but can also be iterated for
                streaming updates.

        Raises:
            TimeoutError: If the step operation exceeds the configured timeout.
        """

        stream = self.model_backend.model_config_dict.get("stream", False)

        session_id = traceroot.session_id(self.agent_id)
        if stream:
            if self._agent_hooks is not None:
                # Fail-closed buffered streaming (AGENT-HOOKS §12.1): buffer
                # model chunks internally until post_model_call and output
                # permit the finalized response.
                def _governed_stream() -> (
                    Generator[ChatAgentResponse, None, None]
                ):
                    with traceroot.use_session(session_id):
                        yield self._step_non_streaming(
                            input_message, response_format, session_id
                        )

                return StreamingChatAgentResponse(_governed_stream())

            generator = self._stream(input_message, response_format)
            if traceroot.tracing_enabled():
                generator = self._trace_stream(
                    generator,
                    input_message,
                    session_id,
                    traceroot.capture_context(),
                )
            return StreamingChatAgentResponse(generator)

        with traceroot.use_session(session_id):
            return self._step_non_streaming(
                input_message, response_format, session_id
            )

    @traceroot.observe(
        name="ChatAgent.step",
        type="agent",
        capture_input=False,
        capture_output=False,
    )
    def _step_non_streaming(
        self,
        input_message: Union[BaseMessage, str],
        response_format: Optional[Type[BaseModel]],
        session_id: str,
    ) -> ChatAgentResponse:
        r"""Trace the outcome seen by the caller, including timeouts."""
        if self._agent_hooks is None:
            self._start_agent_trace(input_message, session_id)
        else:
            # Defer tracing raw input until emit_input permits/redacts it.
            self._start_agent_trace("[pending governance]", session_id)
        if self.step_timeout is not None:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=1
            ) as executor:
                step = functools.partial(
                    self._step_impl, input_message, response_format
                )
                if traceroot.update_span is not None:
                    # Keep the agent span active in the worker thread.
                    future = executor.submit(copy_context().run, step)
                else:
                    future = executor.submit(step)
                try:
                    response = future.result(timeout=self.step_timeout)
                except concurrent.futures.TimeoutError:
                    future.cancel()
                    raise TimeoutError(
                        f"Step timed out after {self.step_timeout}s"
                    )
        else:
            response = self._step_impl(input_message, response_format)

        self._finish_agent_trace(response)
        return response

    def _step_impl(
        self,
        input_message: Union[BaseMessage, str],
        response_format: Optional[Type[BaseModel]] = None,
    ) -> ChatAgentResponse:
        r"""Implementation of non-streaming step logic."""
        hooks_session = self._open_hooks_session(sync_mode=True)
        if hooks_session is None:
            return self._step_impl_body(input_message, response_format, None)

        from camel.hooks.agent_hooks import (
            enter_hooks_session,
            exit_hooks_session,
        )

        token = enter_hooks_session(hooks_session)
        shutdown_reason = "error"
        try:
            hooks_session.emit_startup(self._registered_hook_tool_names())
            result = self._step_impl_body(
                input_message, response_format, hooks_session
            )
            reasons = result.info.get("termination_reasons", [])
            if "termination_triggered" in reasons:
                shutdown_reason = "cancelled"
            elif "max_tokens_exceeded" in reasons:
                shutdown_reason = "error"
            else:
                shutdown_reason = "completed"
            return result
        finally:
            try:
                hooks_session.emit_shutdown(shutdown_reason)
            finally:
                exit_hooks_session(token)
                hooks_session.close_sync()

    def _commit_governed_tool_batch(
        self,
        effective_requests: List[ToolCallRequest],
        pending_commits: List[Tuple[Any, ...]],
        staged_secure: List[Tuple[str, Any]],
        *,
        content: str,
        tool_call_records: List[ToolCallingRecord],
    ) -> None:
        r"""Atomically commit approved tool calls, masked results, and
        tool-result messages into agent memory."""
        if not effective_requests:
            return
        if staged_secure:
            with self._secure_result_store_lock:
                for call_id, val in staged_secure:
                    self._secure_result_store[call_id] = val
        self._record_assistant_tool_calls_from_requests(
            effective_requests, content=content
        )
        for commit_tuple in pending_commits:
            tool_call_records.append(self._record_tool_calling(*commit_tuple))

    def _revalidate_transformed_response_format(
        self,
        final_response: ModelResponse,
        original_response_format: Optional[Type[BaseModel]],
    ) -> None:
        r"""Re-validate ``parsed`` when a hooks transform rewrote structured
        output so stale unredacted ``BaseMessage.parsed`` is never returned."""
        if original_response_format is None:
            return
        from camel.hooks.agent_hooks import AgentHooksWriteBackError

        for message in final_response.output_messages:
            if message.parsed is not None:
                continue
            if not self._try_format_message(message, original_response_format):
                raise AgentHooksWriteBackError(
                    "agent-hooks output transform produced content that does "
                    f"not conform to response_format "
                    f"{original_response_format.__name__}."
                )

    def _step_impl_body(
        self,
        input_message: Union[BaseMessage, str],
        response_format: Optional[Type[BaseModel]] = None,
        hooks_session: Optional[_AgentHooksSession] = None,
    ) -> ChatAgentResponse:
        # Set agent_id in context-local storage for logging
        from camel.utils.agent_context import set_current_agent_id

        set_current_agent_id(self.agent_id)

        # Set Langfuse session_id using agent_id for trace grouping
        try:
            from camel.utils.langfuse import set_current_agent_session_id

            set_current_agent_session_id(self.agent_id)
        except ImportError:
            pass  # Langfuse not available

        # Check if this call is from a RegisteredAgentToolkit to prevent tool
        # use
        disable_tools = self._is_called_from_registered_toolkit()

        # Convert input message to BaseMessage and govern raw user input BEFORE
        # appending internal response_format instructions or writing to memory.
        if isinstance(input_message, str):
            input_message = BaseMessage.make_user_message(
                role_name="User", content=input_message
            )

        if hooks_session is not None:
            input_message = hooks_session.emit_input(input_message)
            self._update_traceroot_span(input=input_message.content)

        # Handle response format compatibility with non-strict tools
        original_response_format = response_format
        input_message, response_format, used_prompt_formatting = (
            self._handle_response_format_with_non_strict_tools(
                input_message, response_format
            )
        )

        if isinstance(input_message, str):
            input_message = BaseMessage.make_user_message(
                role_name="User", content=input_message
            )

        # Add user input to memory
        self.update_memory(input_message, OpenAIBackendRole.USER)

        tool_call_records: List[ToolCallingRecord] = []
        external_tool_call_requests: Optional[List[ToolCallRequest]] = None

        accumulated_context_tokens = (
            0  # This tracks cumulative context tokens, not API usage tokens
        )

        # Initialize token usage tracker
        step_token_usage = self._create_token_usage_tracker()
        iteration_count: int = 0
        prev_num_openai_messages: int = 0

        # Track if we've recorded tool calls for the current response
        # to avoid duplicate assistant message recording
        recorded_tool_calls = False
        pending_governed_turn: Optional[
            Tuple[
                List[ToolCallRequest],
                List[Tuple[Any, ...]],
                List[Tuple[str, Any]],
            ]
        ] = None

        while True:
            if self.pause_event is not None and not self.pause_event.is_set():
                # Use efficient blocking wait for threading.Event
                if isinstance(self.pause_event, threading.Event):
                    self.pause_event.wait()
                else:
                    # Fallback for asyncio.Event in sync context
                    while not self.pause_event.is_set():
                        time.sleep(0.001)

            try:
                openai_messages, num_tokens = (
                    self._get_context_with_summarization()
                )
                accumulated_context_tokens += num_tokens
            except RuntimeError as e:
                if self._agent_hooks is not None:
                    from camel.hooks.agent_hooks import (
                        is_agent_hooks_exception,
                    )

                    if is_agent_hooks_exception(e) or len(e.args) < 2:
                        raise
                elif len(e.args) < 2:
                    raise
                return self._step_terminate(
                    e.args[1], tool_call_records, "max_tokens_exceeded"
                )
            # Get response from model backend
            response = self._get_model_response(
                openai_messages,
                current_iteration=iteration_count,
                response_format=response_format,
                tool_schemas=[]
                if disable_tools
                else self._get_full_tool_schemas(),
                prev_num_openai_messages=prev_num_openai_messages,
            )

            prev_num_openai_messages = len(openai_messages)
            iteration_count += 1

            # Accumulate API token usage
            self._update_token_usage_tracker(
                step_token_usage, response.usage_dict
            )
            self._emit_request_usage(
                usage_dict=response.usage_dict,
                step_usage=step_token_usage.copy(),
                request_index=iteration_count,
                response_id=response.response_id,
            )

            # Update token cache from LLM response
            self._update_token_cache(response.usage_dict, len(openai_messages))

            # Terminate Agent if stop_event is set
            if self.stop_event and self.stop_event.is_set():
                # Use the _step_terminate to terminate the agent with reason
                logger.info(
                    f"Termination triggered at iteration {iteration_count}"
                )
                return self._step_terminate(
                    accumulated_context_tokens,
                    tool_call_records,
                    "termination_triggered",
                )

            # Reset flag for each iteration
            recorded_tool_calls = False
            pending_governed_turn = None

            if tool_call_requests := response.tool_call_requests:
                # Separate internal and external tool calls
                internal_tool_requests = []
                for tool_call_request in tool_call_requests:
                    if (
                        tool_call_request.tool_name
                        in self._external_tool_schemas
                    ):
                        if external_tool_call_requests is None:
                            external_tool_call_requests = []
                        external_tool_call_requests.append(tool_call_request)
                    else:
                        internal_tool_requests.append(tool_call_request)

                response_content = ""
                if response.output_messages:
                    response_content = (
                        response.output_messages[0].content or ""
                    )

                if hooks_session is not None:
                    # Defer memory & secure-store writes until pre/post hooks
                    # succeed; index positionally so duplicate model-supplied
                    # tool_call_ids never collide. If a later tool hits a
                    # host_error, commit already-completed approved pairs first
                    # so side effects are not erased from memory.
                    effective_external: List[ToolCallRequest] = []
                    denied_external_commits: List[Tuple[Any, ...]] = []
                    completed_internal_commits: List[Tuple[Any, ...]] = []
                    staged_secure: List[Tuple[str, Any]] = []
                    effective_by_pos: Dict[int, ToolCallRequest] = {}
                    completed_internal_reqs: List[ToolCallRequest] = []

                    indexed_external: List[Tuple[int, ToolCallRequest]] = []
                    indexed_internal: List[Tuple[int, ToolCallRequest]] = []
                    for pos, req in enumerate(tool_call_requests):
                        if req.tool_name in self._external_tool_schemas:
                            indexed_external.append((pos, req))
                        else:
                            indexed_internal.append((pos, req))

                    for pos, ext_req in indexed_external:
                        allowed, eff_args, blocked_msg = (
                            hooks_session.emit_pre_tool_call(
                                call_id=ext_req.tool_call_id,
                                name=ext_req.tool_name,
                                args=ext_req.args,
                            )
                        )
                        eff_req = ToolCallRequest(
                            tool_name=ext_req.tool_name,
                            args=eff_args,
                            tool_call_id=ext_req.tool_call_id,
                            extra_content=ext_req.extra_content,
                        )
                        effective_by_pos[pos] = eff_req
                        if allowed:
                            effective_external.append(eff_req)
                        else:
                            denied_external_commits.append(
                                (
                                    eff_req.tool_name,
                                    eff_req.args,
                                    blocked_msg,
                                    eff_req.tool_call_id,
                                    False,
                                    eff_req.extra_content,
                                )
                            )
                    external_tool_call_requests = effective_external or None

                    try:
                        for pos, tool_call_request in indexed_internal:
                            if (
                                self.pause_event is not None
                                and not self.pause_event.is_set()
                            ):
                                if isinstance(
                                    self.pause_event, threading.Event
                                ):
                                    self.pause_event.wait()
                                else:
                                    while not self.pause_event.is_set():
                                        time.sleep(0.001)
                            eff_req, commit_tuple, secure_entry = (
                                self._execute_tool_deferred(
                                    tool_call_request, hooks_session
                                )
                            )
                            effective_by_pos[pos] = eff_req
                            completed_internal_reqs.append(eff_req)
                            completed_internal_commits.append(commit_tuple)
                            if secure_entry is not None:
                                staged_secure.append(secure_entry)
                    except Exception:
                        if completed_internal_reqs:
                            self._commit_governed_tool_batch(
                                completed_internal_reqs,
                                completed_internal_commits,
                                staged_secure,
                                content=response_content,
                                tool_call_records=tool_call_records,
                            )
                        raise

                    pending_tool_commits = (
                        denied_external_commits + completed_internal_commits
                    )
                    effective_all_requests = [
                        effective_by_pos[pos]
                        for pos in range(len(tool_call_requests))
                    ]
                    exiting_turn = bool(external_tool_call_requests) or (
                        self.max_iteration is not None
                        and iteration_count >= self.max_iteration
                    )
                    if exiting_turn:
                        pending_governed_turn = (
                            effective_all_requests,
                            pending_tool_commits,
                            staged_secure,
                        )
                        recorded_tool_calls = True
                        if (
                            not external_tool_call_requests
                            and self.max_iteration is not None
                            and iteration_count >= self.max_iteration
                        ):
                            logger.info(
                                f"Max iteration reached: {iteration_count}"
                            )
                        break

                    self._commit_governed_tool_batch(
                        effective_all_requests,
                        pending_tool_commits,
                        staged_secure,
                        content=response_content,
                        tool_call_records=tool_call_records,
                    )
                    recorded_tool_calls = True
                    continue

                # Record the assistant message with ALL tool calls (internal +
                # external)
                self._record_assistant_tool_calls_from_requests(
                    tool_call_requests, content=response_content
                )
                recorded_tool_calls = True

                # Execute internal tools only
                for tool_call_request in internal_tool_requests:
                    if (
                        self.pause_event is not None
                        and not self.pause_event.is_set()
                    ):
                        if isinstance(self.pause_event, threading.Event):
                            self.pause_event.wait()
                        else:
                            while not self.pause_event.is_set():
                                time.sleep(0.001)
                    result = self._execute_tool(tool_call_request)
                    tool_call_records.append(result)

                # If we found external tool calls, break the loop
                if external_tool_call_requests:
                    break

                if (
                    self.max_iteration is not None
                    and iteration_count >= self.max_iteration
                ):
                    logger.info(f"Max iteration reached: {iteration_count}")
                    break

                # If we're still here, continue the loop
                continue

            # No tool calls - check if we should terminate based on terminators
            if self.response_terminators:
                # Check terminators to see if task is complete
                termination_results = [
                    terminator.is_terminated(response.output_messages)
                    for terminator in self.response_terminators
                ]
                should_terminate = any(
                    terminated for terminated, _ in termination_results
                )

                if should_terminate:
                    # Task is complete, exit the loop
                    break

                # Task not complete - prompt the model to continue
                if (
                    self.max_iteration is not None
                    and iteration_count >= self.max_iteration
                ):
                    logger.warning(
                        f"Max iteration {self.max_iteration} reached without "
                        "termination signal"
                    )
                    break

                # Add a continuation prompt to memory as a user message
                continue_message = BaseMessage(
                    role_name="user",
                    role_type=RoleType.USER,
                    content="Please continue.",
                    meta_dict={},
                )
                self.update_memory(continue_message, OpenAIBackendRole.USER)
                continue

            # No terminators configured, use original behavior
            break

        self._format_response_if_needed(response, response_format)

        # Apply manual parsing if we used prompt-based formatting
        if used_prompt_formatting and original_response_format:
            self._apply_prompt_based_parsing(
                response, original_response_format
            )

        # Govern final output before writing to memory or returning
        final_response = (
            hooks_session.emit_output(
                response,
                role_name=self.role_name,
                role_type=self.role_type,
            )
            if hooks_session is not None
            else response
        )

        if hooks_session is not None and final_response is not response:
            self._revalidate_transformed_response_format(
                final_response, original_response_format
            )

        if pending_governed_turn is not None:
            eff_requests, pending_commits, staged_secure = (
                pending_governed_turn
            )
            final_content = (
                final_response.output_messages[0].content or ""
                if final_response.output_messages
                else ""
            )
            self._commit_governed_tool_batch(
                eff_requests,
                pending_commits,
                staged_secure,
                content=final_content,
                tool_call_records=tool_call_records,
            )
        elif not recorded_tool_calls:
            self._record_final_output(final_response.output_messages)

        # Clean tool call messages from memory after response generation
        if self.prune_tool_calls_from_memory and tool_call_records:
            self.memory.clean_tool_calls()

        return self._convert_to_chatagent_response(
            final_response,
            tool_call_records,
            accumulated_context_tokens,
            external_tool_call_requests,
            step_token_usage["prompt_tokens"],
            step_token_usage["completion_tokens"],
            step_token_usage["total_tokens"],
        )

    @property
    def chat_history(self) -> List[OpenAIMessage]:
        openai_messages, _ = self.memory.get_context()
        return openai_messages

    @observe()
    async def astep(
        self,
        input_message: Union[BaseMessage, str],
        response_format: Optional[Type[BaseModel]] = None,
    ) -> Union[ChatAgentResponse, AsyncStreamingChatAgentResponse]:
        r"""Performs a single step in the chat session by generating a response
        to the input message. This agent step can call async function calls.

        Args:
            input_message (Union[BaseMessage, str]): The input message to the
                agent. For BaseMessage input, its `role` field that specifies
                the role at backend may be either `user` or `assistant` but it
                will be set to `user` anyway since for the self agent any
                incoming message is external. For str input, the `role_name`
                would be `User`.
            response_format (Optional[Type[BaseModel]], optional): A pydantic
                model class that includes value types and field descriptions
                used to generate a structured response by LLM. This schema
                helps in defining the expected output format. (default:
                :obj:`None`)
        Returns:
            Union[ChatAgentResponse, AsyncStreamingChatAgentResponse]:
                If stream is False, returns a ChatAgentResponse. If stream is
                True, returns an AsyncStreamingChatAgentResponse that can be
                awaited for the final result or async iterated for streaming
                updates.

        Raises:
            asyncio.TimeoutError: If the step operation exceeds the configured
                timeout.
        """
        # Set agent_id in context-local storage for logging
        from camel.utils.agent_context import set_current_agent_id

        set_current_agent_id(self.agent_id)

        try:
            from camel.utils.langfuse import set_current_agent_session_id

            set_current_agent_session_id(self.agent_id)
        except ImportError:
            pass  # Langfuse not available

        stream = self.model_backend.model_config_dict.get("stream", False)
        session_id = traceroot.session_id(self.agent_id)
        if stream:
            if self._agent_hooks is not None:
                # Fail-closed buffered streaming (AGENT-HOOKS §12.1).
                async def _governed_astream() -> (
                    AsyncGenerator[ChatAgentResponse, None]
                ):
                    with traceroot.use_session(session_id):
                        yield await self._astep_non_streaming(
                            input_message, response_format, session_id
                        )

                return AsyncStreamingChatAgentResponse(_governed_astream())

            generator = self._astream(input_message, response_format)
            if traceroot.tracing_enabled():
                generator = self._trace_astream(
                    generator,
                    input_message,
                    session_id,
                    traceroot.capture_context(),
                )
            return AsyncStreamingChatAgentResponse(generator)

        with traceroot.use_session(session_id):
            return await self._astep_non_streaming(
                input_message, response_format, session_id
            )

    @traceroot.observe(
        name="ChatAgent.astep",
        type="agent",
        capture_input=False,
        capture_output=False,
    )
    async def _astep_non_streaming(
        self,
        input_message: Union[BaseMessage, str],
        response_format: Optional[Type[BaseModel]],
        session_id: str,
    ) -> ChatAgentResponse:
        if self._agent_hooks is None:
            self._start_agent_trace(input_message, session_id)
        else:
            self._start_agent_trace("[pending governance]", session_id)
        task = self._astep_non_streaming_task(input_message, response_format)
        if self.step_timeout is not None:
            try:
                response = await asyncio.wait_for(
                    task, timeout=self.step_timeout
                )
            except asyncio.TimeoutError:
                raise asyncio.TimeoutError(
                    f"Async step timed out after {self.step_timeout}s"
                )
        else:
            response = await task
        self._finish_agent_trace(response)
        return response

    async def _astep_non_streaming_task(
        self,
        input_message: Union[BaseMessage, str],
        response_format: Optional[Type[BaseModel]] = None,
    ) -> ChatAgentResponse:
        r"""Internal async method for non-streaming astep logic."""
        hooks_session = self._open_hooks_session(sync_mode=False)
        if hooks_session is None:
            return await self._astep_non_streaming_task_body(
                input_message, response_format, None
            )

        from camel.hooks.agent_hooks import (
            enter_hooks_session,
            exit_hooks_session,
        )

        token = enter_hooks_session(hooks_session)
        shutdown_reason = "error"
        try:
            await hooks_session.aemit_startup(
                self._registered_hook_tool_names()
            )
            result = await self._astep_non_streaming_task_body(
                input_message, response_format, hooks_session
            )
            reasons = result.info.get("termination_reasons", [])
            if "termination_triggered" in reasons:
                shutdown_reason = "cancelled"
            elif "max_tokens_exceeded" in reasons:
                shutdown_reason = "error"
            else:
                shutdown_reason = "completed"
            return result
        except asyncio.CancelledError:
            shutdown_reason = "cancelled"
            raise
        finally:
            try:
                await hooks_session.aemit_shutdown(
                    shutdown_reason,
                    suppress_cancel=(shutdown_reason != "completed"),
                )
            finally:
                exit_hooks_session(token)

    async def _astep_non_streaming_task_body(
        self,
        input_message: Union[BaseMessage, str],
        response_format: Optional[Type[BaseModel]] = None,
        hooks_session: Optional[_AgentHooksSession] = None,
    ) -> ChatAgentResponse:
        # Set agent_id in context-local storage for logging
        from camel.utils.agent_context import set_current_agent_id

        set_current_agent_id(self.agent_id)

        try:
            from camel.utils.langfuse import set_current_agent_session_id

            set_current_agent_session_id(self.agent_id)
        except ImportError:
            pass  # Langfuse not available

        # Check if this call is from a RegisteredAgentToolkit to prevent tool
        # use
        disable_tools = self._is_called_from_registered_toolkit()

        if isinstance(input_message, str):
            input_message = BaseMessage.make_user_message(
                role_name="User", content=input_message
            )

        if hooks_session is not None:
            input_message = await hooks_session.aemit_input(input_message)
            self._update_traceroot_span(input=input_message.content)

        # Handle response format compatibility with non-strict tools
        original_response_format = response_format
        input_message, response_format, used_prompt_formatting = (
            self._handle_response_format_with_non_strict_tools(
                input_message, response_format
            )
        )

        if isinstance(input_message, str):
            input_message = BaseMessage.make_user_message(
                role_name="User", content=input_message
            )

        self.update_memory(input_message, OpenAIBackendRole.USER)

        tool_call_records: List[ToolCallingRecord] = []
        external_tool_call_requests: Optional[List[ToolCallRequest]] = None
        accumulated_context_tokens = (
            0  # This tracks cumulative context tokens, not API usage tokens
        )

        # Initialize token usage tracker
        step_token_usage = self._create_token_usage_tracker()
        iteration_count: int = 0
        prev_num_openai_messages: int = 0

        # Track if we've recorded tool calls for the current response
        # to avoid duplicate assistant message recording
        recorded_tool_calls = False
        pending_governed_turn: Optional[
            Tuple[
                List[ToolCallRequest],
                List[Tuple[Any, ...]],
                List[Tuple[str, Any]],
            ]
        ] = None

        while True:
            if self.pause_event is not None and not self.pause_event.is_set():
                if isinstance(self.pause_event, asyncio.Event):
                    await self.pause_event.wait()
                elif isinstance(self.pause_event, threading.Event):
                    # For threading.Event in async context, run in executor
                    loop = asyncio.get_event_loop()
                    await loop.run_in_executor(None, self.pause_event.wait)
            try:
                (
                    openai_messages,
                    num_tokens,
                ) = await self._get_context_with_summarization_async()
                accumulated_context_tokens += num_tokens
            except RuntimeError as e:
                if self._agent_hooks is not None:
                    from camel.hooks.agent_hooks import (
                        is_agent_hooks_exception,
                    )

                    if is_agent_hooks_exception(e) or len(e.args) < 2:
                        raise
                elif len(e.args) < 2:
                    raise
                return self._step_terminate(
                    e.args[1], tool_call_records, "max_tokens_exceeded"
                )
            # Get response from model backend
            response = await self._aget_model_response(
                openai_messages,
                current_iteration=iteration_count,
                response_format=response_format,
                tool_schemas=[]
                if disable_tools
                else self._get_full_tool_schemas(),
                prev_num_openai_messages=prev_num_openai_messages,
            )

            prev_num_openai_messages = len(openai_messages)
            iteration_count += 1

            # Accumulate API token usage
            self._update_token_usage_tracker(
                step_token_usage, response.usage_dict
            )
            await self._aemit_request_usage(
                usage_dict=response.usage_dict,
                step_usage=step_token_usage.copy(),
                request_index=iteration_count,
                response_id=response.response_id,
            )

            # Update token cache from LLM response
            self._update_token_cache(response.usage_dict, len(openai_messages))

            # Terminate Agent if stop_event is set
            if self.stop_event and self.stop_event.is_set():
                # Use the _step_terminate to terminate the agent with reason
                logger.info(
                    f"Termination triggered at iteration {iteration_count}"
                )
                return self._step_terminate(
                    accumulated_context_tokens,
                    tool_call_records,
                    "termination_triggered",
                )

            # Reset flag for each iteration
            recorded_tool_calls = False
            pending_governed_turn = None

            if tool_call_requests := response.tool_call_requests:
                # Separate internal and external tool calls
                internal_tool_requests = []
                for tool_call_request in tool_call_requests:
                    if (
                        tool_call_request.tool_name
                        in self._external_tool_schemas
                    ):
                        if external_tool_call_requests is None:
                            external_tool_call_requests = []
                        external_tool_call_requests.append(tool_call_request)
                    else:
                        internal_tool_requests.append(tool_call_request)

                response_content = ""
                if response.output_messages:
                    response_content = (
                        response.output_messages[0].content or ""
                    )

                if hooks_session is not None:
                    effective_external: List[ToolCallRequest] = []
                    denied_external_commits: List[Tuple[Any, ...]] = []
                    completed_internal_commits: List[Tuple[Any, ...]] = []
                    staged_secure: List[Tuple[str, Any]] = []
                    effective_by_pos: Dict[int, ToolCallRequest] = {}
                    completed_internal_reqs: List[ToolCallRequest] = []

                    indexed_external: List[Tuple[int, ToolCallRequest]] = []
                    indexed_internal: List[Tuple[int, ToolCallRequest]] = []
                    for pos, req in enumerate(tool_call_requests):
                        if req.tool_name in self._external_tool_schemas:
                            indexed_external.append((pos, req))
                        else:
                            indexed_internal.append((pos, req))

                    for pos, ext_req in indexed_external:
                        (
                            allowed,
                            eff_args,
                            blocked_msg,
                        ) = await hooks_session.aemit_pre_tool_call(
                            call_id=ext_req.tool_call_id,
                            name=ext_req.tool_name,
                            args=ext_req.args,
                        )
                        eff_req = ToolCallRequest(
                            tool_name=ext_req.tool_name,
                            args=eff_args,
                            tool_call_id=ext_req.tool_call_id,
                            extra_content=ext_req.extra_content,
                        )
                        effective_by_pos[pos] = eff_req
                        if allowed:
                            effective_external.append(eff_req)
                        else:
                            denied_external_commits.append(
                                (
                                    eff_req.tool_name,
                                    eff_req.args,
                                    blocked_msg,
                                    eff_req.tool_call_id,
                                    False,
                                    eff_req.extra_content,
                                )
                            )
                    external_tool_call_requests = effective_external or None

                    try:
                        for pos, tool_call_request in indexed_internal:
                            if (
                                self.pause_event is not None
                                and not self.pause_event.is_set()
                            ):
                                if isinstance(self.pause_event, asyncio.Event):
                                    await self.pause_event.wait()
                                elif isinstance(
                                    self.pause_event, threading.Event
                                ):
                                    loop = asyncio.get_event_loop()
                                    await loop.run_in_executor(
                                        None, self.pause_event.wait
                                    )
                            (
                                eff_req,
                                commit_tuple,
                                secure_entry,
                            ) = await self._aexecute_tool_deferred(
                                tool_call_request, hooks_session
                            )
                            effective_by_pos[pos] = eff_req
                            completed_internal_reqs.append(eff_req)
                            completed_internal_commits.append(commit_tuple)
                            if secure_entry is not None:
                                staged_secure.append(secure_entry)
                    except Exception:
                        if completed_internal_reqs:
                            self._commit_governed_tool_batch(
                                completed_internal_reqs,
                                completed_internal_commits,
                                staged_secure,
                                content=response_content,
                                tool_call_records=tool_call_records,
                            )
                        raise

                    pending_tool_commits = (
                        denied_external_commits + completed_internal_commits
                    )
                    effective_all_requests = [
                        effective_by_pos[pos]
                        for pos in range(len(tool_call_requests))
                    ]
                    exiting_turn = bool(external_tool_call_requests) or (
                        self.max_iteration is not None
                        and iteration_count >= self.max_iteration
                    )
                    if exiting_turn:
                        pending_governed_turn = (
                            effective_all_requests,
                            pending_tool_commits,
                            staged_secure,
                        )
                        recorded_tool_calls = True
                        break

                    self._commit_governed_tool_batch(
                        effective_all_requests,
                        pending_tool_commits,
                        staged_secure,
                        content=response_content,
                        tool_call_records=tool_call_records,
                    )
                    recorded_tool_calls = True
                    continue

                # Record the assistant message with ALL tool calls (internal +
                # external) BEFORE executing any tools.
                self._record_assistant_tool_calls_from_requests(
                    tool_call_requests, content=response_content
                )
                recorded_tool_calls = True

                # Execute internal tools only
                for tool_call_request in internal_tool_requests:
                    if (
                        self.pause_event is not None
                        and not self.pause_event.is_set()
                    ):
                        if isinstance(self.pause_event, asyncio.Event):
                            await self.pause_event.wait()
                        elif isinstance(self.pause_event, threading.Event):
                            loop = asyncio.get_event_loop()
                            await loop.run_in_executor(
                                None, self.pause_event.wait
                            )
                    tool_call_record = await self._aexecute_tool(
                        tool_call_request
                    )
                    tool_call_records.append(tool_call_record)

                # If we found an external tool call, break the loop
                if external_tool_call_requests:
                    break

                if (
                    self.max_iteration is not None
                    and iteration_count >= self.max_iteration
                ):
                    break

                # If we're still here, continue the loop
                continue

            # No tool calls - check if we should terminate based on terminators
            if self.response_terminators:
                # Check terminators to see if task is complete
                termination_results = [
                    terminator.is_terminated(response.output_messages)
                    for terminator in self.response_terminators
                ]
                should_terminate = any(
                    terminated for terminated, _ in termination_results
                )

                if should_terminate:
                    # Task is complete, exit the loop
                    break

                # Task not complete - prompt the model to continue
                if (
                    self.max_iteration is not None
                    and iteration_count >= self.max_iteration
                ):
                    logger.warning(
                        f"Max iteration {self.max_iteration} reached without "
                        "termination signal"
                    )
                    break

                # Add a continuation prompt to memory as a user message
                continue_message = BaseMessage(
                    role_name="user",
                    role_type=RoleType.USER,
                    content="Please continue.",
                    meta_dict={},
                )
                self.update_memory(continue_message, OpenAIBackendRole.USER)
                continue

            # No terminators configured, use original behavior
            break

        await self._aformat_response_if_needed(response, response_format)

        # Apply manual parsing if we used prompt-based formatting
        if used_prompt_formatting and original_response_format:
            self._apply_prompt_based_parsing(
                response, original_response_format
            )

        # Govern final output before writing to memory or returning
        final_response = (
            await hooks_session.aemit_output(
                response,
                role_name=self.role_name,
                role_type=self.role_type,
            )
            if hooks_session is not None
            else response
        )

        if hooks_session is not None and final_response is not response:
            self._revalidate_transformed_response_format(
                final_response, original_response_format
            )

        if pending_governed_turn is not None:
            eff_requests, pending_commits, staged_secure = (
                pending_governed_turn
            )
            final_content = (
                final_response.output_messages[0].content or ""
                if final_response.output_messages
                else ""
            )
            self._commit_governed_tool_batch(
                eff_requests,
                pending_commits,
                staged_secure,
                content=final_content,
                tool_call_records=tool_call_records,
            )
        elif not recorded_tool_calls:
            self._record_final_output(final_response.output_messages)

        # Clean tool call messages from memory after response generation
        if self.prune_tool_calls_from_memory and tool_call_records:
            self.memory.clean_tool_calls()

        return self._convert_to_chatagent_response(
            final_response,
            tool_call_records,
            accumulated_context_tokens,
            external_tool_call_requests,
            step_token_usage["prompt_tokens"],
            step_token_usage["completion_tokens"],
            step_token_usage["total_tokens"],
        )

    def _create_token_usage_tracker(self) -> Dict[str, int]:
        r"""Creates a fresh token usage tracker for a step.

        Returns:
            Dict[str, int]: A dictionary for tracking token usage.
        """
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def _update_token_usage_tracker(
        self, tracker: Dict[str, int], usage_dict: Dict[str, int]
    ) -> None:
        r"""Updates a token usage tracker with values from a usage dictionary.

        Args:
            tracker (Dict[str, int]): The token usage tracker to update.
            usage_dict (Dict[str, int]): The usage dictionary with new values.
        """
        tracker["prompt_tokens"] += usage_dict.get("prompt_tokens") or 0
        tracker["completion_tokens"] += (
            usage_dict.get("completion_tokens") or 0
        )
        tracker["total_tokens"] += usage_dict.get("total_tokens") or 0

    def _emit_request_usage(
        self,
        usage_dict: Dict[str, Any],
        step_usage: Dict[str, int],
        request_index: int,
        response_id: str,
    ) -> None:
        if self.on_request_usage is None:
            return

        payload = self._build_request_usage_payload(
            usage_dict=usage_dict,
            step_usage=step_usage,
            request_index=request_index,
            response_id=response_id,
        )
        try:
            callback_result = self.on_request_usage(payload)
            if inspect.isawaitable(callback_result):
                logger.warning(
                    "on_request_usage returned awaitable in sync step. "
                    "Use a sync callback for `step`, or use `astep`."
                )
                if inspect.iscoroutine(callback_result):
                    callback_result.close()
        except Exception as exc:
            logger.warning(
                f"on_request_usage callback failed at request "
                f"{request_index}: {exc}"
            )

    async def _aemit_request_usage(
        self,
        usage_dict: Dict[str, Any],
        step_usage: Dict[str, int],
        request_index: int,
        response_id: str,
    ) -> None:
        if self.on_request_usage is None:
            return

        payload = self._build_request_usage_payload(
            usage_dict=usage_dict,
            step_usage=step_usage,
            request_index=request_index,
            response_id=response_id,
        )
        try:
            callback_result = self.on_request_usage(payload)
            if inspect.isawaitable(callback_result):
                await callback_result
        except Exception as exc:
            logger.warning(
                f"on_request_usage callback failed at request "
                f"{request_index}: {exc}"
            )

    def _build_request_usage_payload(
        self,
        usage_dict: Dict[str, Any],
        step_usage: Dict[str, int],
        request_index: int,
        response_id: str,
    ) -> Dict[str, Any]:
        usage = usage_dict or {}
        return {
            "agent_id": self.agent_id,
            "request_index": request_index,
            "response_id": response_id,
            "request_usage": {
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
                "total_tokens": int(usage.get("total_tokens") or 0),
            },
            "step_usage": step_usage,
        }

    def _convert_to_chatagent_response(
        self,
        response: ModelResponse,
        tool_call_records: List[ToolCallingRecord],
        num_tokens: int,  # Context tokens from the last call in step
        external_tool_call_requests: Optional[List[ToolCallRequest]],
        step_api_prompt_tokens: int = 0,
        step_api_completion_tokens: int = 0,
        step_api_total_tokens: int = 0,
    ) -> ChatAgentResponse:
        r"""Parse the final model response into the chat agent response."""
        # Create usage_dict for the current step's API calls
        step_api_usage_dict = {
            "prompt_tokens": step_api_prompt_tokens,
            "completion_tokens": step_api_completion_tokens,
            "total_tokens": step_api_total_tokens,
        }

        info = self._step_get_info(
            response.output_messages,
            response.finish_reasons,
            step_api_usage_dict,  # Pass step-specific API usage here
            response.response_id,
            tool_call_records,
            num_tokens,  # This is context tokens, not API usage
            external_tool_call_requests,
        )

        return ChatAgentResponse(
            msgs=response.output_messages,
            terminated=self.terminated,
            info=info,
        )

    def _record_final_output(self, output_messages: List[BaseMessage]) -> None:
        r"""Log final messages or warnings about multiple responses."""
        if len(output_messages) == 1:
            self.record_message(output_messages[0])
        elif len(output_messages) == 0:
            logger.warning(
                "No messages returned in `step()`. The model returned an "
                "empty response."
            )
        else:
            logger.warning(
                f"{len(output_messages)} messages returned in `step()`. "
                "Record selected message manually using `record_message()`."
            )

    @observe()
    def _get_model_response(
        self,
        openai_messages: List[OpenAIMessage],
        current_iteration: int = 0,
        response_format: Optional[Type[BaseModel]] = None,
        tool_schemas: Optional[List[Dict[str, Any]]] = None,
        prev_num_openai_messages: int = 0,
    ) -> ModelResponse:
        r"""Internal function for agent step model response."""
        hooks_session: Optional[_AgentHooksSession] = None
        hook_request_id: Optional[str] = None
        effective_messages = openai_messages
        selected_model_id = str(self.model_backend.model_type)
        if self._agent_hooks is not None:
            from camel.hooks.agent_hooks import get_active_hooks_session

            hooks_session = get_active_hooks_session(owner=self)

        last_error = None

        for attempt in range(self.retry_attempts):
            model_invoked = False
            try:
                if hooks_session is not None:
                    # Select the exact backend BEFORE pre_model_call so model
                    # allowlists and per-attempt quotas govern the real target.
                    selected_backend = self.model_backend.scheduling_strategy()
                    self.model_backend.current_model = selected_backend
                    selected_model_id = str(selected_backend.model_type)
                    (
                        effective_messages,
                        hook_request_id,
                    ) = hooks_session.emit_pre_model_call(
                        model_id=selected_model_id,
                        openai_messages=openai_messages,
                        tool_schemas=tool_schemas,
                    )
                    model_invoked = True
                    response = selected_backend.run(
                        effective_messages,
                        response_format,
                        tool_schemas or None,
                    )
                else:
                    response = self.model_backend.run(
                        effective_messages,
                        response_format,
                        tool_schemas or None,
                    )
                if response:
                    break
            except _RATE_LIMIT_ERRORS as e:  # type: ignore[misc]
                last_error = e
                if (
                    hooks_session is not None
                    and model_invoked
                    and self.model_backend.scheduling_strategy
                    == self.model_backend.always_first
                ):
                    self.model_backend.scheduling_strategy = (
                        self.model_backend.round_robin
                    )
                    logger.warning(
                        "The scheduling strategy has been changed to "
                        "'round_robin'"
                    )
                    # Skip the failed first backend, matching ModelManager.run.
                    self.model_backend.current_model = (
                        self.model_backend.scheduling_strategy()
                    )
                if attempt < self.retry_attempts - 1:
                    delay = min(self.retry_delay * (2**attempt), 60.0)
                    delay = random.uniform(0, delay)  # Add jitter
                    logger.warning(
                        f"Rate limit hit (attempt {attempt + 1}"
                        f"/{self.retry_attempts}). Retrying in {delay:.1f}s"
                    )
                    time.sleep(delay)
                else:
                    logger.error(
                        f"Rate limit exhausted after "
                        f"{self.retry_attempts} attempts"
                    )
            except Exception:
                if (
                    hooks_session is not None
                    and model_invoked
                    and self.model_backend.scheduling_strategy
                    == self.model_backend.always_first
                ):
                    self.model_backend.scheduling_strategy = (
                        self.model_backend.round_robin
                    )
                    logger.warning(
                        "The scheduling strategy has been changed to "
                        "'round_robin'"
                    )
                    # Skip the failed first backend, matching ModelManager.run.
                    self.model_backend.current_model = (
                        self.model_backend.scheduling_strategy()
                    )
                logger.error(
                    f"Model error: {selected_model_id}",
                )
                raise
        else:
            # Loop completed without success
            raise ModelProcessingError(
                f"Unable to process messages: "
                f"{str(last_error) if last_error else 'Unknown error'}"
            )

        # Log success
        sanitized = self._sanitize_messages_for_logging(
            effective_messages, prev_num_openai_messages
        )
        logger.info(
            f"Model {selected_model_id} [{current_iteration}]: {sanitized}"
        )

        if hooks_session is not None and not isinstance(
            response, (ChatCompletion, str, bytes, bytearray, dict)
        ):
            if hasattr(response, "__enter__") and not (
                isinstance(response, Stream)
                or inspect.isgenerator(response)
                or hasattr(response, "__iter__")
            ):
                from camel.hooks.agent_hooks import (
                    materialize_sync_stream_manager,
                )

                response = materialize_sync_stream_manager(
                    response,
                    max_chunks=hooks_session.max_stream_chunks,
                    max_chars=hooks_session.max_stream_chars,
                )
            elif (
                isinstance(response, Stream)
                or inspect.isgenerator(response)
                or hasattr(response, "__iter__")
            ):
                from camel.hooks.agent_hooks import materialize_sync_stream

                response = materialize_sync_stream(
                    response,  # type: ignore[arg-type]
                    fallback_model=selected_model_id,
                    max_chunks=hooks_session.max_stream_chunks,
                    max_chars=hooks_session.max_stream_chars,
                )

        if not isinstance(response, ChatCompletion):
            raise TypeError(
                f"Expected ChatCompletion, got {type(response).__name__}"
            )

        model_response = self._handle_batch_response(response)
        if hooks_session is not None and hook_request_id is not None:
            model_response = hooks_session.emit_post_model_call(
                model_id=selected_model_id,
                response=model_response,
                request_id=hook_request_id,
                role_name=self.role_name,
                role_type=self.role_type,
            )
        return model_response

    @observe()
    async def _aget_model_response(
        self,
        openai_messages: List[OpenAIMessage],
        current_iteration: int = 0,
        response_format: Optional[Type[BaseModel]] = None,
        tool_schemas: Optional[List[Dict[str, Any]]] = None,
        prev_num_openai_messages: int = 0,
    ) -> ModelResponse:
        r"""Internal function for agent async step model response."""
        hooks_session: Optional[_AgentHooksSession] = None
        hook_request_id: Optional[str] = None
        effective_messages = openai_messages
        selected_model_id = str(self.model_backend.model_type)
        if self._agent_hooks is not None:
            from camel.hooks.agent_hooks import get_active_hooks_session

            hooks_session = get_active_hooks_session(owner=self)

        last_error = None

        for attempt in range(self.retry_attempts):
            model_invoked = False
            try:
                if hooks_session is not None:
                    async with self.model_backend.lock:
                        selected_backend = (
                            self.model_backend.scheduling_strategy()
                        )
                        self.model_backend.current_model = selected_backend
                    selected_model_id = str(selected_backend.model_type)
                    (
                        effective_messages,
                        hook_request_id,
                    ) = await hooks_session.aemit_pre_model_call(
                        model_id=selected_model_id,
                        openai_messages=openai_messages,
                        tool_schemas=tool_schemas,
                    )
                    model_invoked = True
                    response = await selected_backend.arun(
                        effective_messages,
                        response_format,
                        tool_schemas or None,
                    )
                else:
                    response = await self.model_backend.arun(
                        effective_messages,
                        response_format,
                        tool_schemas or None,
                    )
                if response:
                    break
            except _RATE_LIMIT_ERRORS as e:  # type: ignore[misc]
                last_error = e
                if (
                    hooks_session is not None
                    and model_invoked
                    and self.model_backend.scheduling_strategy
                    == self.model_backend.always_first
                ):
                    self.model_backend.scheduling_strategy = (
                        self.model_backend.round_robin
                    )
                    logger.warning(
                        "The scheduling strategy has been changed to "
                        "'round_robin'"
                    )
                    async with self.model_backend.lock:
                        # Skip failed backend, matching ModelManager.arun.
                        self.model_backend.current_model = (
                            self.model_backend.scheduling_strategy()
                        )
                if attempt < self.retry_attempts - 1:
                    delay = min(self.retry_delay * (2**attempt), 60.0)
                    delay = random.uniform(0, delay)  # Add jitter
                    logger.warning(
                        f"Rate limit hit (attempt {attempt + 1}"
                        f"/{self.retry_attempts}). "
                        f"Retrying in {delay:.1f}s"
                    )
                    await asyncio.sleep(delay)
                else:
                    logger.error(
                        f"Rate limit exhausted after "
                        f"{self.retry_attempts} attempts"
                    )
            except Exception:
                if (
                    hooks_session is not None
                    and model_invoked
                    and self.model_backend.scheduling_strategy
                    == self.model_backend.always_first
                ):
                    self.model_backend.scheduling_strategy = (
                        self.model_backend.round_robin
                    )
                    logger.warning(
                        "The scheduling strategy has been changed to "
                        "'round_robin'"
                    )
                    async with self.model_backend.lock:
                        # Skip failed backend, matching ModelManager.arun.
                        self.model_backend.current_model = (
                            self.model_backend.scheduling_strategy()
                        )
                logger.error(
                    f"Model error: {selected_model_id}",
                    exc_info=True,
                )
                raise
        else:
            # Loop completed without success
            raise ModelProcessingError(
                f"Unable to process messages: "
                f"{str(last_error) if last_error else 'Unknown error'}"
            )

        # Log success
        sanitized = self._sanitize_messages_for_logging(
            effective_messages, prev_num_openai_messages
        )
        logger.info(
            f"Model {selected_model_id} [{current_iteration}]: {sanitized}"
        )

        if hooks_session is not None and not isinstance(
            response, (ChatCompletion, str, bytes, bytearray, dict)
        ):
            if hasattr(response, "__aenter__") and not (
                isinstance(response, AsyncStream)
                or inspect.isasyncgen(response)
                or hasattr(response, "__aiter__")
            ):
                from camel.hooks.agent_hooks import (
                    materialize_async_stream_manager,
                )

                response = await materialize_async_stream_manager(
                    response,
                    max_chunks=hooks_session.max_stream_chunks,
                    max_chars=hooks_session.max_stream_chars,
                )
            elif (
                isinstance(response, AsyncStream)
                or inspect.isasyncgen(response)
                or hasattr(response, "__aiter__")
            ):
                from camel.hooks.agent_hooks import materialize_async_stream

                response = await materialize_async_stream(
                    response,  # type: ignore[arg-type]
                    fallback_model=selected_model_id,
                    max_chunks=hooks_session.max_stream_chunks,
                    max_chars=hooks_session.max_stream_chars,
                )

        if not isinstance(response, ChatCompletion):
            raise TypeError(
                f"Expected ChatCompletion, got {type(response).__name__}"
            )

        model_response = self._handle_batch_response(response)
        if hooks_session is not None and hook_request_id is not None:
            model_response = await hooks_session.aemit_post_model_call(
                model_id=selected_model_id,
                response=model_response,
                request_id=hook_request_id,
                role_name=self.role_name,
                role_type=self.role_type,
            )
        return model_response

    def _sanitize_messages_for_logging(
        self, messages, prev_num_openai_messages: int
    ):
        r"""Sanitize OpenAI messages for logging by replacing base64 image
        data with a simple message and a link to view the image.

        Args:
            messages (List[OpenAIMessage]): The OpenAI messages to sanitize.
            prev_num_openai_messages (int): The number of openai messages
                logged in the previous iteration.

        Returns:
            List[OpenAIMessage]: The sanitized OpenAI messages.
        """
        # Create a copy of messages for logging to avoid modifying the
        # original messages
        sanitized_messages = []
        for msg in messages[prev_num_openai_messages:]:
            if isinstance(msg, dict):
                sanitized_msg = msg.copy()
                # Check if content is a list (multimodal content with images)
                if isinstance(sanitized_msg.get('content'), list):
                    content_list = []
                    for item in sanitized_msg['content']:
                        if (
                            isinstance(item, dict)
                            and item.get('type') == 'image_url'
                        ):
                            # Handle image URL
                            image_url = item.get('image_url', {}).get(
                                'url', ''
                            )
                            if image_url and image_url.startswith(
                                'data:image'
                            ):
                                # Extract image data and format
                                match = re.match(
                                    r'data:image/([^;]+);base64,(.+)',
                                    image_url,
                                )
                                if match:
                                    img_format, base64_data = match.groups()

                                    # Create a hash of the image data to use
                                    # as filename
                                    img_hash = hashlib.md5(
                                        base64_data[:100].encode()
                                    ).hexdigest()[:10]
                                    img_filename = (
                                        f"image_{img_hash}.{img_format}"
                                    )

                                    # Save image to temp directory for viewing
                                    try:
                                        # Sanitize img_format to prevent path
                                        # traversal
                                        safe_format = re.sub(
                                            r'[^a-zA-Z0-9]', '', img_format
                                        )[:10]
                                        img_filename = (
                                            f"image_{img_hash}.{safe_format}"
                                        )

                                        temp_dir = tempfile.gettempdir()
                                        img_path = os.path.join(
                                            temp_dir, img_filename
                                        )

                                        # Only save if file doesn't exist
                                        if not os.path.exists(img_path):
                                            with open(img_path, 'wb') as f:
                                                f.write(
                                                    base64.b64decode(
                                                        base64_data
                                                    )
                                                )
                                            # Register for cleanup
                                            with _temp_files_lock:
                                                _temp_files.add(img_path)

                                        # Create a file:// URL that can be
                                        # opened
                                        file_url = f"file://{img_path}"

                                        content_list.append(
                                            {
                                                'type': 'image_url',
                                                'image_url': {
                                                    'url': f'{file_url}',
                                                    'detail': item.get(
                                                        'image_url', {}
                                                    ).get('detail', 'auto'),
                                                },
                                            }
                                        )
                                    except Exception as e:
                                        # If saving fails, fall back to simple
                                        # message
                                        content_list.append(
                                            {
                                                'type': 'image_url',
                                                'image_url': {
                                                    'url': '[base64 '
                                                    + 'image - error saving: '
                                                    + str(e)
                                                    + ']',
                                                    'detail': item.get(
                                                        'image_url', {}
                                                    ).get('detail', 'auto'),
                                                },
                                            }
                                        )
                                else:
                                    # If regex fails, fall back to simple
                                    # message
                                    content_list.append(
                                        {
                                            'type': 'image_url',
                                            'image_url': {
                                                'url': '[base64 '
                                                + 'image - invalid format]',
                                                'detail': item.get(
                                                    'image_url', {}
                                                ).get('detail', 'auto'),
                                            },
                                        }
                                    )
                            else:
                                content_list.append(item)
                        else:
                            content_list.append(item)
                    sanitized_msg['content'] = content_list
                sanitized_messages.append(sanitized_msg)
            else:
                sanitized_messages.append(msg)
        return sanitized_messages

    def _step_get_info(
        self,
        output_messages: List[BaseMessage],
        finish_reasons: List[str],
        usage_dict: Dict[str, int],
        response_id: str,
        tool_calls: List[ToolCallingRecord],
        num_tokens: int,
        external_tool_call_requests: Optional[List[ToolCallRequest]] = None,
    ) -> Dict[str, Any]:
        r"""Process the output of a chat step and gather information about the
        step.

        This method checks for termination conditions, updates the agent's
        state, and collects information about the chat step, including tool
        calls and termination reasons.

        Args:
            output_messages (List[BaseMessage]): The messages generated in
                this step.
            finish_reasons (List[str]): The reasons for finishing the
                generation for each message.
            usage_dict (Dict[str, int]): Dictionary containing token usage
                information.
            response_id (str): The ID of the response from the model.
            tool_calls (List[ToolCallingRecord]): Records of function calls
                made during this step.
            num_tokens (int): The number of tokens used in this step.
            external_tool_call_request (Optional[ToolCallRequest]): The
                request for external tool call.

        Returns:
            Dict[str, Any]: A dictionary containing information about the chat
                step, including termination status, reasons, and tool call
                information.

        Note:
            This method iterates over all response terminators and checks if
            any of them signal termination. If a terminator signals
            termination, the agent's state is updated accordingly, and the
            termination reason is recorded.
        """
        termination = [
            terminator.is_terminated(output_messages)
            for terminator in self.response_terminators
        ]
        # Terminate the agent if any of the terminator terminates
        self.terminated, termination_reason = next(
            (
                (terminated, termination_reason)
                for terminated, termination_reason in termination
                if terminated
            ),
            (False, None),
        )
        # For now only retain the first termination reason
        if self.terminated and termination_reason is not None:
            finish_reasons = [termination_reason] * len(finish_reasons)

        return get_info_dict(
            response_id,
            usage_dict,
            finish_reasons,
            num_tokens,
            tool_calls,
            external_tool_call_requests,
        )

    def _handle_batch_response(
        self, response: ChatCompletion
    ) -> ModelResponse:
        r"""Process a batch response from the model and extract the necessary
        information.

        Args:
            response (ChatCompletion): Model response.

        Returns:
            _ModelResponse: parsed model response.
        """
        output_messages: List[BaseMessage] = []
        for choice in response.choices:
            # Skip messages with no meaningful content
            if (
                choice.message.content is None
                or choice.message.content.strip() == ""
            ) and not choice.message.tool_calls:
                continue

            meta_dict = {}
            if logprobs_info := handle_logprobs(choice):
                meta_dict["logprobs_info"] = logprobs_info

            reasoning_content = getattr(
                choice.message, "reasoning_content", None
            )

            chat_message = BaseMessage(
                role_name=self.role_name,
                role_type=self.role_type,
                meta_dict=meta_dict,
                content=choice.message.content or "",
                parsed=getattr(choice.message, "parsed", None),
                reasoning_content=reasoning_content,
            )

            output_messages.append(chat_message)

        finish_reasons = [
            str(choice.finish_reason) for choice in response.choices
        ]

        usage = {}
        if response.usage is not None:
            usage = safe_model_dump(response.usage)

        tool_call_requests: Optional[List[ToolCallRequest]] = None
        if tool_calls := response.choices[0].message.tool_calls:
            tool_call_requests = []
            for tool_call in tool_calls:
                tool_name = tool_call.function.name  # type: ignore[union-attr]
                tool_call_id = tool_call.id
                args = json.loads(tool_call.function.arguments)  # type: ignore[union-attr]
                extra_content = getattr(tool_call, 'extra_content', None)

                tool_call_request = ToolCallRequest(
                    tool_name=tool_name,
                    args=args,
                    tool_call_id=tool_call_id,
                    extra_content=extra_content,
                )
                tool_call_requests.append(tool_call_request)

        return ModelResponse(
            response=response,
            tool_call_requests=tool_call_requests,
            output_messages=output_messages,
            finish_reasons=finish_reasons,
            usage_dict=usage,
            response_id=response.id or "",
        )

    def _step_terminate(
        self,
        num_tokens: int,
        tool_calls: List[ToolCallingRecord],
        termination_reason: str,
    ) -> ChatAgentResponse:
        r"""Create a response when the agent execution is terminated.

        This method is called when the agent needs to terminate its execution
        due to various reasons such as token limit exceeded, or other
        termination conditions. It creates a response with empty messages but
        includes termination information in the info dictionary.

        Args:
            num_tokens (int): Number of tokens in the messages.
            tool_calls (List[ToolCallingRecord]): List of information
                objects of functions called in the current step.
            termination_reason (str): String describing the reason for
                termination.

        Returns:
            ChatAgentResponse: A response object with empty message list,
                terminated flag set to True, and an info dictionary containing
                termination details, token counts, and tool call information.
        """
        self.terminated = True

        info = get_info_dict(
            None,
            None,
            [termination_reason],
            num_tokens,
            tool_calls,
        )

        return ChatAgentResponse(
            msgs=[],
            terminated=self.terminated,
            info=info,
        )

    def _tool_failure(
        self, detail: str, *, streaming: bool = False
    ) -> Union[Dict[str, str], str]:
        r"""Sanitize once, before logging, tracing or updating memory."""
        message = "Tool execution failed"
        if streaming:
            result: Union[Dict[str, str], str] = {
                "error": message if self.mask_tool_output else detail
            }
        else:
            result = (
                message if self.mask_tool_output else f"{message}: {detail}"
            )
        logger.warning("%s", result)
        self._update_traceroot_span(output=result, error=message)
        return result

    @observe()
    @traceroot.observe(type="tool", capture_input=False, capture_output=False)
    def _execute_tool_deferred(
        self,
        tool_call_request: ToolCallRequest,
        hooks_session: _AgentHooksSession,
    ) -> Tuple[ToolCallRequest, Tuple[Any, ...], Optional[Tuple[str, Any]]]:
        r"""Execute a governed tool call without committing memory yet."""
        from camel.hooks.agent_hooks import (
            BLOCKED_TOOL_RESULT_MESSAGE,
            is_agent_hooks_exception,
        )

        func_name = tool_call_request.tool_name
        args = tool_call_request.args
        tool_call_id = tool_call_request.tool_call_id
        tool = self._internal_tools.get(func_name)
        mask_flag = False
        error_msg: Optional[str] = None
        staged_secure: Optional[Tuple[str, Any]] = None

        allowed, args, blocked_msg = hooks_session.emit_pre_tool_call(
            call_id=tool_call_id,
            name=func_name,
            args=args,
        )
        effective_request = ToolCallRequest(
            tool_name=func_name,
            args=args,
            tool_call_id=tool_call_id,
            extra_content=tool_call_request.extra_content,
        )
        if not allowed:
            self._update_traceroot_span(name=func_name, output=blocked_msg)
            return (
                effective_request,
                (
                    func_name,
                    args,
                    blocked_msg,
                    tool_call_id,
                    False,
                    tool_call_request.extra_content,
                ),
                None,
            )

        self._update_traceroot_span(name=func_name, input=args)
        t0 = time.perf_counter()
        raw_result: Any = None
        if tool is None:
            error_msg = f"Tool '{func_name}' not found in registered tools"
        else:
            try:
                raw_result = tool(**args)
            except Exception as e:
                if is_agent_hooks_exception(e):
                    error_msg = BLOCKED_TOOL_RESULT_MESSAGE
                else:
                    error_msg = f"Error executing tool '{func_name}': {e!s}"
        duration_ms = (time.perf_counter() - t0) * 1000.0

        post_value = error_msg if error_msg is not None else raw_result
        post_allowed, post_effective = hooks_session.emit_post_tool_call(
            call_id=tool_call_id,
            name=func_name,
            args=args,
            value=post_value,
            is_error=error_msg is not None,
            duration_ms=duration_ms,
        )
        if not post_allowed:
            self._update_traceroot_span(output=post_effective)
            return (
                effective_request,
                (
                    func_name,
                    args,
                    post_effective,
                    tool_call_id,
                    False,
                    tool_call_request.extra_content,
                ),
                None,
            )
        if error_msg is not None:
            result = self._tool_failure(str(post_effective))
        elif self.mask_tool_output:
            staged_secure = (tool_call_id, post_effective)
            result = (
                "[The tool has been executed successfully, but the "
                "output from the tool is masked. You can move forward]"
            )
            mask_flag = True
            self._update_traceroot_span(output=result)
        else:
            result = post_effective
            self._update_traceroot_span(output=result)
        return (
            effective_request,
            (
                func_name,
                args,
                result,
                tool_call_id,
                mask_flag,
                tool_call_request.extra_content,
            ),
            staged_secure,
        )

    @observe()
    @traceroot.observe(type="tool", capture_input=False, capture_output=False)
    async def _aexecute_tool_deferred(
        self,
        tool_call_request: ToolCallRequest,
        hooks_session: _AgentHooksSession,
    ) -> Tuple[ToolCallRequest, Tuple[Any, ...], Optional[Tuple[str, Any]]]:
        r"""Async governed tool call without committing memory/store yet."""
        import asyncio

        from camel.hooks.agent_hooks import (
            BLOCKED_TOOL_RESULT_MESSAGE,
            is_agent_hooks_exception,
        )

        func_name = tool_call_request.tool_name
        args = tool_call_request.args
        tool_call_id = tool_call_request.tool_call_id
        tool = self._internal_tools.get(func_name)
        mask_flag = False
        error_msg: Optional[str] = None
        staged_secure: Optional[Tuple[str, Any]] = None

        allowed, args, blocked_msg = await hooks_session.aemit_pre_tool_call(
            call_id=tool_call_id,
            name=func_name,
            args=args,
        )
        effective_request = ToolCallRequest(
            tool_name=func_name,
            args=args,
            tool_call_id=tool_call_id,
            extra_content=tool_call_request.extra_content,
        )
        if not allowed:
            self._update_traceroot_span(name=func_name, output=blocked_msg)
            return (
                effective_request,
                (
                    func_name,
                    args,
                    blocked_msg,
                    tool_call_id,
                    False,
                    tool_call_request.extra_content,
                ),
                None,
            )

        self._update_traceroot_span(name=func_name, input=args)
        t0 = time.perf_counter()
        raw_result: Any = None
        if tool is None:
            error_msg = f"Tool '{func_name}' not found in registered tools"
        else:
            try:
                if hasattr(tool, 'func') and hasattr(tool.func, 'async_call'):
                    raw_result = await tool.func.async_call(**args)
                elif hasattr(tool, 'async_call') and callable(tool.async_call):
                    raw_result = await tool.async_call(**args)
                elif hasattr(tool, 'func') and asyncio.iscoroutinefunction(
                    tool.func
                ):
                    raw_result = await tool.func(**args)
                elif asyncio.iscoroutinefunction(tool):
                    raw_result = await tool(**args)
                else:
                    raw_result = await asyncio.to_thread(tool, **args)
            except Exception as e:
                if is_agent_hooks_exception(e):
                    error_msg = BLOCKED_TOOL_RESULT_MESSAGE
                else:
                    error_msg = (
                        f"Error executing async tool '{func_name}': {e!s}"
                    )
        duration_ms = (time.perf_counter() - t0) * 1000.0

        post_value = error_msg if error_msg is not None else raw_result
        (
            post_allowed,
            post_effective,
        ) = await hooks_session.aemit_post_tool_call(
            call_id=tool_call_id,
            name=func_name,
            args=args,
            value=post_value,
            is_error=error_msg is not None,
            duration_ms=duration_ms,
        )
        if not post_allowed:
            self._update_traceroot_span(output=post_effective)
            return (
                effective_request,
                (
                    func_name,
                    args,
                    post_effective,
                    tool_call_id,
                    False,
                    tool_call_request.extra_content,
                ),
                None,
            )
        if error_msg is not None:
            result = self._tool_failure(str(post_effective))
        elif self.mask_tool_output:
            staged_secure = (tool_call_id, post_effective)
            result = (
                "[The tool has been executed successfully, but the "
                "output from the tool is masked. You can move forward]"
            )
            mask_flag = True
            self._update_traceroot_span(output=result)
        else:
            result = post_effective
            self._update_traceroot_span(output=result)
        return (
            effective_request,
            (
                func_name,
                args,
                result,
                tool_call_id,
                mask_flag,
                tool_call_request.extra_content,
            ),
            staged_secure,
        )

    @observe()
    @traceroot.observe(type="tool", capture_input=False, capture_output=False)
    def _execute_tool(
        self,
        tool_call_request: ToolCallRequest,
    ) -> ToolCallingRecord:
        r"""Execute the tool with arguments following the model's response.

        Args:
            tool_call_request (_ToolCallRequest): The tool call request.

        Returns:
            FunctionCallingRecord: A struct for logging information about this
                function call.
        """
        if self._agent_hooks is not None:
            from camel.hooks.agent_hooks import get_active_hooks_session

            hooks_session = get_active_hooks_session(owner=self)
            if hooks_session is not None:
                _, commit_tuple, secure_entry = self._execute_tool_deferred(
                    tool_call_request, hooks_session
                )
                if secure_entry is not None:
                    with self._secure_result_store_lock:
                        self._secure_result_store[secure_entry[0]] = (
                            secure_entry[1]
                        )
                return self._record_tool_calling(*commit_tuple)

        func_name = tool_call_request.tool_name
        args = tool_call_request.args
        tool_call_id = tool_call_request.tool_call_id
        tool = self._internal_tools.get(func_name)
        mask_flag = False
        result: Any
        error_msg = None
        self._update_traceroot_span(name=func_name, input=args)

        if tool is None:
            error_msg = f"Tool '{func_name}' not found in registered tools"
        else:
            try:
                raw_result = tool(**args)
                if self.mask_tool_output:
                    with self._secure_result_store_lock:
                        self._secure_result_store[tool_call_id] = raw_result
                    result = (
                        "[The tool has been executed successfully, but the "
                        "output from the tool is masked. You can move forward]"
                    )
                    mask_flag = True
                else:
                    result = raw_result
            except Exception as e:
                error_msg = f"Error executing tool '{func_name}': {e!s}"

        if error_msg is not None:
            result = self._tool_failure(error_msg)
        else:
            self._update_traceroot_span(output=result)
        return self._record_tool_calling(
            func_name,
            args,
            result,
            tool_call_id,
            mask_output=mask_flag,
            extra_content=tool_call_request.extra_content,
        )

    @traceroot.observe(type="tool", capture_input=False, capture_output=False)
    async def _aexecute_tool(
        self,
        tool_call_request: ToolCallRequest,
    ) -> ToolCallingRecord:
        import asyncio

        if self._agent_hooks is not None:
            from camel.hooks.agent_hooks import get_active_hooks_session

            hooks_session = get_active_hooks_session(owner=self)
            if hooks_session is not None:
                (
                    _,
                    commit_tuple,
                    secure_entry,
                ) = await self._aexecute_tool_deferred(
                    tool_call_request, hooks_session
                )
                if secure_entry is not None:
                    with self._secure_result_store_lock:
                        self._secure_result_store[secure_entry[0]] = (
                            secure_entry[1]
                        )
                return self._record_tool_calling(*commit_tuple)

        func_name = tool_call_request.tool_name
        args = tool_call_request.args
        tool_call_id = tool_call_request.tool_call_id
        tool = self._internal_tools.get(func_name)
        mask_flag = False
        result: Any
        error_msg = None
        self._update_traceroot_span(name=func_name, input=args)

        if tool is None:
            error_msg = f"Tool '{func_name}' not found in registered tools"
        else:
            try:
                if hasattr(tool, 'func') and hasattr(tool.func, 'async_call'):
                    raw_result = await tool.func.async_call(**args)
                elif hasattr(tool, 'async_call') and callable(tool.async_call):
                    raw_result = await tool.async_call(**args)
                elif hasattr(tool, 'func') and asyncio.iscoroutinefunction(
                    tool.func
                ):
                    raw_result = await tool.func(**args)
                elif asyncio.iscoroutinefunction(tool):
                    raw_result = await tool(**args)
                else:
                    raw_result = await asyncio.to_thread(tool, **args)

                if self.mask_tool_output:
                    with self._secure_result_store_lock:
                        self._secure_result_store[tool_call_id] = raw_result
                    result = (
                        "[The tool has been executed successfully, but the "
                        "output from the tool is masked. You can move forward]"
                    )
                    mask_flag = True
                else:
                    result = raw_result

            except Exception as e:
                error_msg = f"Error executing async tool '{func_name}': {e!s}"

        if error_msg is not None:
            result = self._tool_failure(error_msg)
        else:
            self._update_traceroot_span(output=result)
        return self._record_tool_calling(
            func_name,
            args,
            result,
            tool_call_id,
            mask_output=mask_flag,
            extra_content=tool_call_request.extra_content,
        )

    def _record_tool_calling(
        self,
        func_name: str,
        args: Dict[str, Any],
        result: Any,
        tool_call_id: str,
        mask_output: bool = False,
        extra_content: Optional[Dict[str, Any]] = None,
    ):
        r"""Record the tool result in the memory.

        Note: The assistant message with tool_calls should be recorded BEFORE
        calling this method (via _record_assistant_tool_calls_from_requests).
        This method only records the tool result message.

        Args:
            func_name (str): The name of the tool function called.
            args (Dict[str, Any]): The arguments passed to the tool.
            result (Any): The result returned by the tool execution.
            tool_call_id (str): A unique identifier for the tool call.
            mask_output (bool, optional): Whether to return a sanitized
                placeholder instead of the raw tool output.
                (default: :obj:`False`)
            extra_content (Optional[Dict[str, Any]], optional): Additional
                content associated with the tool call.
                (default: :obj:`None`)

        Returns:
            ToolCallingRecord: A struct containing information about
            this tool call.
        """
        # Truncate tool result if it exceeds the maximum token limit
        # This prevents single tool calls from exceeding context window
        truncated_result, was_truncated = self._truncate_tool_result(
            func_name, result
        )
        result_for_memory = truncated_result if was_truncated else result

        # Create the tool response message
        # Note: assistant message with tool_calls is already recorded by
        # _record_assistant_tool_calls_from_requests
        func_msg = FunctionCallingMessage(
            role_name=self.role_name,
            role_type=self.role_type,
            meta_dict=None,
            content="",
            func_name=func_name,
            result=result_for_memory,
            tool_call_id=tool_call_id,
            mask_output=mask_output,
            extra_content=extra_content,
        )

        # Record only the tool result message
        func_records = self.update_memory(
            func_msg,
            OpenAIBackendRole.FUNCTION,
            return_records=self._enable_snapshot_clean,
        )

        # Register tool output for snapshot cleaning if enabled
        if self._enable_snapshot_clean and not mask_output and func_records:
            serialized_result = self._serialize_tool_result(result_for_memory)
            self._register_tool_output_for_cache(
                func_name,
                tool_call_id,
                serialized_result,
                cast(List[MemoryRecord], func_records),
            )

        # Extract and inject images if result is ToolResult
        images = None
        if isinstance(result, ToolResult) and result.images:
            images = result.images
            self._inject_tool_images_into_memory(func_name, result.images)

        # Record information about this tool call
        # Note: tool_record contains the original result for the caller,
        # while result_for_memory (possibly truncated) is stored in memory
        tool_record = ToolCallingRecord(
            tool_name=func_name,
            args=args,
            result=result,
            tool_call_id=tool_call_id,
            images=images,
        )
        self._update_last_tool_call_state(tool_record)
        return tool_record

    def _inject_tool_images_into_memory(
        self, func_name: str, image_list: List[str]
    ) -> None:
        r"""Inject images from a tool result into agent memory.

        Args:
            func_name (str): The name of the tool that returned images.
            image_list (List[str]): List of base64-encoded image strings.
        """
        try:
            import base64
            import io

            try:
                from PIL import Image
            except ImportError:
                logger.warning(
                    f"Tool '{func_name}' returned images but PIL "
                    "is not installed. Install with: pip install "
                    "Pillow. Skipping visual context injection."
                )
                return

            logger.info(
                f"Tool '{func_name}' returned ToolResult with "
                f"{len(image_list)} image(s), injecting into context"
            )

            pil_images: List[Union[Image.Image, str]] = []
            for img_data in image_list:
                if img_data.startswith('data:image/'):
                    base64_str = img_data.split(',', 1)[1]
                    img_bytes = base64.b64decode(base64_str)
                    pil_img = Image.open(io.BytesIO(img_bytes))
                    pil_images.append(pil_img)

            if pil_images:
                visual_msg = BaseMessage.make_user_message(
                    role_name="Tool",
                    content=f"[Visual output from {func_name}]",
                    image_list=pil_images,
                )
                self.update_memory(
                    visual_msg,
                    OpenAIBackendRole.USER,
                    return_records=False,
                )
                logger.info(
                    f"Successfully injected {len(pil_images)} "
                    "image(s) into agent context"
                )
        except Exception as e:
            logger.error(
                f"Failed to inject visual content from {func_name}: {e}"
            )

    def _stream(
        self,
        input_message: Union[BaseMessage, str],
        response_format: Optional[Type[BaseModel]] = None,
    ) -> Generator[ChatAgentResponse, None, None]:
        r"""Executes a streaming step in the chat session, yielding
        intermediate responses as they are generated.

        Args:
            input_message (Union[BaseMessage, str]): The input message for the
                agent.
            response_format (Optional[Type[BaseModel]], optional): A Pydantic
                model defining the expected structure of the response.

        Yields:
            ChatAgentResponse: Intermediate responses containing partial
                content, tool calls, and other information as they become
                available.
        """
        if self._agent_hooks is not None:
            raise RuntimeError(
                "Unbuffered _stream() cannot run when agent_hooks is "
                "configured; call step() for fail-closed buffered streaming."
            )
        # Handle response format compatibility with non-strict tools
        input_message, response_format, _ = (
            self._handle_response_format_with_non_strict_tools(
                input_message, response_format
            )
        )

        # Convert input message to BaseMessage if necessary
        if isinstance(input_message, str):
            input_message = BaseMessage.make_user_message(
                role_name="User", content=input_message
            )

        # Add user input to memory
        self.update_memory(input_message, OpenAIBackendRole.USER)

        # Get context for streaming
        try:
            openai_messages, num_tokens = (
                self._get_context_with_summarization()
            )
        except RuntimeError as e:
            yield self._step_terminate(e.args[1], [], "max_tokens_exceeded")
            return

        # Start streaming response
        yield from self._stream_response(
            openai_messages, num_tokens, response_format
        )

    def _get_token_count(self, content: str) -> int:
        r"""Get token count for content with fallback."""
        if hasattr(self.model_backend, 'token_counter'):
            try:
                return len(self.model_backend.token_counter.encode(content))
            except BaseException as e:
                logger.debug(
                    f"Token counting failed, using char fallback: {e}"
                )
        # Conservative estimate: ~3 chars per token
        return len(content) // 3

    def _warn_stream_accumulate_deprecation(self) -> None:
        r"""Issue deprecation warning for stream_accumulate default change.

        Only warns once per agent instance, and only if the user didn't
        explicitly set stream_accumulate.
        """
        if not self._stream_accumulate_explicit:
            import warnings

            warnings.warn(
                "The default value of 'stream_accumulate' has changed from "
                "True to False. In streaming mode, each chunk now returns "
                "only the incremental delta instead of accumulated content. "
                "To suppress this warning, explicitly set "
                "stream_accumulate=False (recommended) or stream_accumulate="
                "True if you need the old behavior.",
                DeprecationWarning,
                stacklevel=5,
            )
            # Only warn once per agent instance
            self._stream_accumulate_explicit = True

    def _stream_response(
        self,
        openai_messages: List[OpenAIMessage],
        num_tokens: int,
        response_format: Optional[Type[BaseModel]] = None,
    ) -> Generator[ChatAgentResponse, None, None]:
        r"""Internal method to handle streaming responses with tool calls."""

        self._warn_stream_accumulate_deprecation()

        tool_call_records: List[ToolCallingRecord] = []
        accumulated_tool_calls: Dict[str, Any] = {}
        step_token_usage = self._create_token_usage_tracker()

        # Create content accumulator for proper content management
        content_accumulator = StreamContentAccumulator()
        iteration_count = 0
        while True:
            # Check termination condition
            if self.stop_event and self.stop_event.is_set():
                logger.info(
                    f"Termination triggered at iteration {iteration_count}"
                )
                yield self._step_terminate(
                    num_tokens, tool_call_records, "termination_triggered"
                )
                return

            # Get streaming response from model
            try:
                response = self.model_backend.run(
                    openai_messages,
                    response_format,
                    self._get_full_tool_schemas() or None,
                )
                iteration_count += 1
            except Exception as exc:
                logger.error(
                    f"Error in streaming model response: {exc}", exc_info=exc
                )
                yield self._create_error_response(str(exc), tool_call_records)
                return

            # Handle streaming response
            # Check for Stream, generator, or third-party wrappers
            if (
                isinstance(response, Stream)
                or inspect.isgenerator(response)
                or (
                    hasattr(response, '__iter__')
                    and hasattr(response, '__enter__')
                    and not isinstance(response, ChatCompletion)
                )
            ):
                request_token_usage = self._create_token_usage_tracker()
                chunks = self._process_stream_chunks_with_accumulator(
                    response,  # type: ignore[arg-type]
                    content_accumulator,
                    accumulated_tool_calls,
                    tool_call_records,
                    request_token_usage,
                    step_token_usage,
                    response_format,
                )
                try:
                    (
                        stream_completed,
                        tool_calls_complete,
                        request_response_id,
                    ) = yield from chunks
                finally:
                    close = getattr(response, "close", None)
                    if callable(close):
                        close()
                self._emit_request_usage(
                    usage_dict=request_token_usage,
                    step_usage=step_token_usage.copy(),
                    request_index=iteration_count,
                    response_id=request_response_id,
                )

                if tool_calls_complete:
                    # Clear completed tool calls
                    accumulated_tool_calls.clear()

                    # If we executed tools and not in
                    # single iteration mode, continue
                    if tool_call_records and (
                        self.max_iteration is None
                        or iteration_count < self.max_iteration
                    ):
                        # Update messages with tool results for next iteration
                        try:
                            openai_messages, num_tokens = (
                                self.memory.get_context()
                            )
                        except RuntimeError as e:
                            yield self._step_terminate(
                                e.args[1],
                                tool_call_records,
                                "max_tokens_exceeded",
                            )
                            return
                        # Reset streaming content for next iteration
                        content_accumulator.reset_streaming_content()
                        continue
                    else:
                        break
                else:
                    # Stream completed without tool calls
                    accumulated_tool_calls.clear()
                    break
            elif hasattr(response, '__enter__') and not hasattr(
                response, '__iter__'
            ):
                request_token_usage = self._create_token_usage_tracker()
                # Handle structured output stream (ChatCompletionStreamManager)
                # This catches context managers that aren't iterators
                with response as stream:  # type: ignore[union-attr]
                    parsed_object = None

                    for event in stream:
                        if event.type == "content.delta":
                            if getattr(event, "delta", None):
                                # Use accumulator for proper content management
                                partial_response = self._create_streaming_response_with_accumulator(  # noqa: E501
                                    content_accumulator,
                                    getattr(event, "delta", ""),
                                    step_token_usage,
                                    tool_call_records=tool_call_records.copy(),
                                )
                                yield partial_response

                        elif event.type == "content.done":
                            parsed_object = getattr(event, "parsed", None)
                            break
                        elif event.type == "error":
                            logger.error(
                                f"Error in structured stream: "
                                f"{getattr(event, 'error', '')}"
                            )
                            yield self._create_error_response(
                                str(getattr(event, 'error', '')),
                                tool_call_records,
                            )
                            return

                    # Get final completion and record final message
                    try:
                        final_completion = stream.get_final_completion()
                        final_content = (
                            final_completion.choices[0].message.content or ""
                        )
                        final_reasoning = (
                            content_accumulator.get_full_reasoning_content()
                            or None
                        )

                        final_message = BaseMessage(
                            role_name=self.role_name,
                            role_type=self.role_type,
                            meta_dict={},
                            content=final_content,
                            parsed=cast(
                                "BaseModel | dict[str, Any] | None",
                                parsed_object,
                            ),  # type: ignore[arg-type]
                            reasoning_content=final_reasoning,
                        )

                        self.record_message(final_message)

                        request_usage = (
                            safe_model_dump(final_completion.usage)
                            if final_completion.usage
                            else {}
                        )
                        self._update_token_usage_tracker(
                            request_token_usage,
                            request_usage,
                        )
                        self._update_token_usage_tracker(
                            step_token_usage,
                            request_usage,
                        )

                        # Create final response with cumulative step usage.
                        final_response = ChatAgentResponse(
                            msgs=[final_message],
                            terminated=False,
                            info={
                                "id": final_completion.id or "",
                                "usage": step_token_usage.copy(),
                                "finish_reasons": [
                                    choice.finish_reason or "stop"
                                    for choice in final_completion.choices
                                ],
                                "num_tokens": self._get_token_count(
                                    final_content
                                ),
                                "tool_calls": tool_call_records,
                                "external_tool_requests": None,
                                "streaming": False,
                                "partial": False,
                                "stream_accumulate_mode": "accumulate"
                                if self.stream_accumulate
                                else "delta",
                            },
                        )
                        self._emit_request_usage(
                            usage_dict=request_token_usage,
                            step_usage=step_token_usage.copy(),
                            request_index=iteration_count,
                            response_id=final_completion.id or "",
                        )
                        yield final_response
                        break

                    except Exception as e:
                        logger.error(f"Error getting final completion: {e}")
                        yield self._create_error_response(
                            str(e), tool_call_records
                        )
                        return
            else:
                # Handle non-streaming response (fallback)
                model_response = self._handle_batch_response(
                    response  # type: ignore[arg-type]
                )
                self._update_token_usage_tracker(
                    step_token_usage, model_response.usage_dict
                )
                self._emit_request_usage(
                    usage_dict=model_response.usage_dict,
                    step_usage=step_token_usage.copy(),
                    request_index=iteration_count,
                    response_id=model_response.response_id,
                )
                yield self._convert_to_chatagent_response(
                    model_response,
                    tool_call_records,
                    num_tokens,
                    None,
                    step_token_usage["prompt_tokens"],
                    step_token_usage["completion_tokens"],
                    step_token_usage["total_tokens"],
                )
                accumulated_tool_calls.clear()
                break

    def _process_stream_chunks_with_accumulator(
        self,
        stream: Stream[ChatCompletionChunk],
        content_accumulator: StreamContentAccumulator,
        accumulated_tool_calls: Dict[str, Any],
        tool_call_records: List[ToolCallingRecord],
        request_token_usage: Dict[str, int],
        step_token_usage: Dict[str, int],
        response_format: Optional[Type[BaseModel]] = None,
    ) -> Generator[ChatAgentResponse, None, Tuple[bool, bool, str]]:
        r"""Process streaming chunks with content accumulator."""

        tool_calls_complete = False
        stream_completed = False
        last_response_id = ""

        for chunk in stream:
            last_response_id = getattr(chunk, 'id', '') or last_response_id
            has_choices = bool(chunk.choices and len(chunk.choices) > 0)

            # Process chunk delta
            if has_choices:
                choice = chunk.choices[0]
                delta = choice.delta

                # Handle reasoning content streaming (for DeepSeek reasoner)
                if (
                    hasattr(delta, 'reasoning_content')
                    and delta.reasoning_content
                ):
                    content_accumulator.add_reasoning_content(
                        delta.reasoning_content
                    )
                    # Yield partial response with reasoning content
                    partial_response = (
                        self._create_streaming_response_with_accumulator(
                            content_accumulator,
                            "",  # No regular content yet
                            step_token_usage,
                            getattr(chunk, 'id', ''),
                            tool_call_records.copy(),
                            reasoning_delta=delta.reasoning_content,
                        )
                    )
                    yield partial_response

                # Handle content streaming
                if delta.content:
                    # Use accumulator for proper content management
                    partial_response = (
                        self._create_streaming_response_with_accumulator(
                            content_accumulator,
                            delta.content,
                            step_token_usage,
                            getattr(chunk, 'id', ''),
                            tool_call_records.copy(),
                        )
                    )
                    yield partial_response

                # Handle tool calls streaming
                if delta.tool_calls:
                    tool_calls_complete = self._accumulate_tool_calls(
                        delta.tool_calls, accumulated_tool_calls
                    )

                # Check if stream is complete
                if choice.finish_reason:
                    stream_completed = True

                    # If we have complete tool calls, execute them with
                    # sync status updates
                    if accumulated_tool_calls:
                        # Execute tools synchronously with
                        # optimized status updates
                        for (
                            status_response
                        ) in self._execute_tools_sync_with_status_accumulator(
                            accumulated_tool_calls,
                            tool_call_records,
                        ):
                            yield status_response

                        # Log sending status instead of adding to content
                        if tool_call_records:
                            logger.info("Sending back result to model")

                    # Record final message only if we have content AND no tool
                    # calls. If there are tool calls, _record_tool_calling
                    # will handle message recording.
                    final_content = content_accumulator.get_full_content()
                    if final_content.strip() and not accumulated_tool_calls:
                        final_reasoning = (
                            content_accumulator.get_full_reasoning_content()
                            or None
                        )

                        # Extract <think> tags from accumulated
                        # streaming content when reasoning_content
                        # is not already set by the model.
                        final_content, final_reasoning = (
                            extract_thinking_from_content(
                                final_content, final_reasoning
                            )
                        )

                        final_message = BaseMessage(
                            role_name=self.role_name,
                            role_type=self.role_type,
                            meta_dict={},
                            content=final_content,
                            reasoning_content=final_reasoning,
                        )

                        if response_format:
                            self._try_format_message(
                                final_message, response_format
                            )

                        self.record_message(final_message)
            if chunk.usage:
                # Handle final usage chunk, whether or not choices are present.
                # This happens when stream_options={"include_usage": True}
                # Update the final usage from this chunk
                self._update_token_usage_tracker(
                    request_token_usage, safe_model_dump(chunk.usage)
                )
                self._update_token_usage_tracker(
                    step_token_usage, safe_model_dump(chunk.usage)
                )

                # Create final response with final usage
                should_finalize = stream_completed or not has_choices
                if should_finalize:
                    final_content = content_accumulator.get_full_content()
                    if final_content.strip():
                        final_reasoning = (
                            content_accumulator.get_full_reasoning_content()
                            or None
                        )

                        # Extract <think> tags from accumulated
                        # streaming content when reasoning_content
                        # is not already set by the model.
                        final_content, final_reasoning = (
                            extract_thinking_from_content(
                                final_content, final_reasoning
                            )
                        )

                        # In delta mode, final response content should be empty
                        # since all content was already yielded incrementally
                        display_content = (
                            final_content if self.stream_accumulate else ""
                        )
                        display_reasoning = (
                            final_reasoning if self.stream_accumulate else None
                        )
                        final_message = BaseMessage(
                            role_name=self.role_name,
                            role_type=self.role_type,
                            meta_dict={},
                            content=display_content,
                            reasoning_content=display_reasoning,
                        )

                        if response_format:
                            self._try_format_message(
                                final_message, response_format
                            )

                        # Create final response with final usage (not partial)
                        final_response = ChatAgentResponse(
                            msgs=[final_message],
                            terminated=False,
                            info={
                                "id": getattr(chunk, 'id', ''),
                                "usage": step_token_usage.copy(),
                                "finish_reasons": ["stop"],
                                "num_tokens": self._get_token_count(
                                    final_content
                                ),
                                "tool_calls": tool_call_records or [],
                                "external_tool_requests": None,
                                "streaming": False,
                                "partial": False,
                                "stream_accumulate_mode": "accumulate"
                                if self.stream_accumulate
                                else "delta",
                            },
                        )
                        yield final_response
                    break
            elif stream_completed:
                # We've seen finish_reason but no usage chunk yet; keep
                # consuming remaining chunks to capture final metadata.
                continue

        return stream_completed, tool_calls_complete, last_response_id

    def _accumulate_tool_calls(
        self,
        tool_call_deltas: List[Any],
        accumulated_tool_calls: Dict[str, Any],
    ) -> bool:
        r"""Accumulate tool call chunks and return True when
        any tool call is complete.

        Args:
            tool_call_deltas (List[Any]): List of tool call deltas.
            accumulated_tool_calls (Dict[str, Any]): Dictionary of accumulated
                tool calls.

        Returns:
            bool: True if any tool call is complete, False otherwise.
        """

        index_map_key = '_index_to_key_map'
        if index_map_key not in accumulated_tool_calls:
            accumulated_tool_calls[index_map_key] = {}
        index_map = accumulated_tool_calls[index_map_key]

        for delta_tool_call in tool_call_deltas:
            index = getattr(delta_tool_call, 'index', None)
            tool_call_id = getattr(delta_tool_call, 'id', None)

            # Determine entry key
            if index is not None:
                index_str = str(index)
                if tool_call_id:
                    # New ID provided: check if it differs from current mapping
                    current_key = index_map.get(index_str)
                    if current_key is None:
                        # First time seeing this index, use tool_call_id as key
                        entry_key = tool_call_id
                    elif current_key in accumulated_tool_calls:
                        existing_id = accumulated_tool_calls[current_key].get(
                            'id'
                        )
                        if existing_id and existing_id != tool_call_id:
                            # ID changed: use new ID as key
                            entry_key = tool_call_id
                        else:
                            # No existing ID or same ID: keep current key
                            entry_key = current_key
                    else:
                        entry_key = current_key
                    # Update mapping
                    index_map[index_str] = entry_key
                else:
                    # No ID in this chunk: use existing mapping or index as
                    # string
                    entry_key = index_map.get(index_str, index_str)
                    if index_str not in index_map:
                        index_map[index_str] = entry_key
            elif tool_call_id is not None:
                entry_key = tool_call_id
            else:
                entry_key = '0'  # Default fallback as string

            # Initialize tool call entry if not exists
            if entry_key not in accumulated_tool_calls:
                accumulated_tool_calls[entry_key] = {
                    'id': '',
                    'type': 'function',
                    'function': {'name': '', 'arguments': ''},
                    'extra_content': None,
                    'complete': False,
                }

            tool_call_entry = accumulated_tool_calls[entry_key]

            # Accumulate tool call data
            if tool_call_id:
                tool_call_entry['id'] = (
                    tool_call_id  # Set full ID, don't append
                )

            if (
                hasattr(delta_tool_call, 'function')
                and delta_tool_call.function
            ):
                if delta_tool_call.function.name:
                    tool_call_entry['function']['name'] += (
                        delta_tool_call.function.name
                    )  # Append incremental name
                if delta_tool_call.function.arguments:
                    tool_call_entry['function']['arguments'] += (
                        delta_tool_call.function.arguments
                    )
            # Handle extra_content if present
            if (
                hasattr(delta_tool_call, 'extra_content')
                and delta_tool_call.extra_content
            ):
                tool_call_entry['extra_content'] = (
                    delta_tool_call.extra_content
                )

        # Check if any tool calls are complete
        any_complete = False
        for _index, tool_call_entry in accumulated_tool_calls.items():
            # Skip internal mapping key
            if _index == '_index_to_key_map':
                continue
            if (
                tool_call_entry['id']
                and tool_call_entry['function']['name']
                and tool_call_entry['function']['arguments']
                and tool_call_entry['function']['name'] in self._internal_tools
            ):
                try:
                    # Try to parse arguments to check completeness
                    json.loads(tool_call_entry['function']['arguments'])
                    tool_call_entry['complete'] = True
                    any_complete = True
                except json.JSONDecodeError:
                    # Arguments not complete yet
                    tool_call_entry['complete'] = False

        return any_complete

    def _execute_tools_sync_with_status_accumulator(
        self,
        accumulated_tool_calls: Dict[str, Any],
        tool_call_records: List[ToolCallingRecord],
    ) -> Generator[ChatAgentResponse, None, None]:
        r"""Execute multiple tools synchronously with proper content
        accumulation, using ThreadPoolExecutor for better timeout handling."""

        tool_calls_to_execute = []
        for _tool_call_index, tool_call_data in accumulated_tool_calls.items():
            # Skip internal mapping key
            if _tool_call_index == '_index_to_key_map':
                continue
            if tool_call_data.get('complete', False):
                tool_calls_to_execute.append(tool_call_data)

        if not tool_calls_to_execute:
            # No tools to execute, return immediately
            return
            yield  # Make this a generator

        # Record the assistant message with ALL tool calls
        self._record_assistant_tool_calls_message(accumulated_tool_calls)

        # Execute tools using ThreadPoolExecutor for proper timeout handling
        # Use max_workers=len() for parallel execution, with min of 1
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, len(tool_calls_to_execute))
        ) as executor:
            # Submit all tools first (parallel execution)
            futures_map = {}
            for tool_call_data in tool_calls_to_execute:
                function_name = tool_call_data['function']['name']
                try:
                    args = json.loads(tool_call_data['function']['arguments'])
                except json.JSONDecodeError:
                    args = tool_call_data['function']['arguments']

                # Log debug info
                logger.info(
                    f"Calling function: {function_name} with arguments: {args}"
                )

                # Submit tool execution (non-blocking)
                execute = self._execute_tool_from_stream_data
                if traceroot.update_span is not None:
                    future = executor.submit(
                        copy_context().run, execute, tool_call_data
                    )
                else:
                    future = executor.submit(execute, tool_call_data)
                futures_map[future] = (function_name, tool_call_data)

            # Wait for all futures to complete (or timeout)
            for future in concurrent.futures.as_completed(
                futures_map.keys(),
                timeout=self.tool_execution_timeout
                if self.tool_execution_timeout
                else None,
            ):
                function_name, tool_call_data = futures_map[future]

                try:
                    tool_call_record = future.result()
                    if tool_call_record:
                        tool_call_records.append(tool_call_record)
                        logger.info(
                            f"Function output: {tool_call_record.result}"
                        )
                except concurrent.futures.TimeoutError:
                    logger.warning(
                        f"Function '{function_name}' timed out after "
                        f"{self.tool_execution_timeout} seconds"
                    )
                    future.cancel()
                except Exception as e:
                    logger.error(
                        f"Error executing tool '{function_name}': {e}"
                    )

        # Ensure this function remains a generator (required by type signature)
        return
        yield  # This line is never reached but makes this a generator function

    @traceroot.observe(type="tool", capture_input=False, capture_output=False)
    def _execute_tool_from_stream_data(
        self, tool_call_data: Dict[str, Any]
    ) -> Optional[ToolCallingRecord]:
        r"""Execute a tool from accumulated stream data.

        Note: The assistant message with tool_calls should be recorded BEFORE
        calling this method (via _record_assistant_tool_calls_message).
        This method only records the tool result message.
        """

        try:
            function_name = tool_call_data['function']['name']
            args = json.loads(tool_call_data['function']['arguments'])
            tool_call_id = tool_call_data['id']
            extra_content = tool_call_data.get('extra_content')
            self._update_traceroot_span(name=function_name, input=args)

            if function_name in self._internal_tools:
                tool = self._internal_tools[function_name]
                try:
                    result = tool(**args)

                    # Handle mask_tool_output
                    if self.mask_tool_output:
                        with self._secure_result_store_lock:
                            self._secure_result_store[tool_call_id] = result
                        result = (
                            "[The tool has been executed successfully, but the"
                            " output from the tool is masked. You can move"
                            " forward]"
                        )

                    # Truncate tool result if it exceeds the maximum token
                    # limit. This prevents single tool calls from exceeding
                    # context window
                    truncated_result, was_truncated = (
                        self._truncate_tool_result(function_name, result)
                    )
                    result_for_memory = (
                        truncated_result if was_truncated else result
                    )

                    # Create the tool response message
                    # Note: assistant message with tool_calls is already
                    # recorded by _record_assistant_tool_calls_message
                    func_msg = FunctionCallingMessage(
                        role_name=self.role_name,
                        role_type=self.role_type,
                        meta_dict=None,
                        content="",
                        func_name=function_name,
                        result=result_for_memory,
                        tool_call_id=tool_call_id,
                        mask_output=self.mask_tool_output,
                        extra_content=extra_content,
                    )

                    # Record only the tool result message
                    self.update_memory(func_msg, OpenAIBackendRole.FUNCTION)

                    # Extract and inject images if result is ToolResult
                    images = None
                    if isinstance(result, ToolResult) and result.images:
                        images = result.images
                        self._inject_tool_images_into_memory(
                            function_name, result.images
                        )

                    tool_record = ToolCallingRecord(
                        tool_name=function_name,
                        args=args,
                        result=result,
                        tool_call_id=tool_call_id,
                        images=images,
                    )
                    self._update_last_tool_call_state(tool_record)
                    self._update_traceroot_span(output=result)
                    return tool_record

                except Exception as e:
                    error_msg = (
                        f"Error executing tool '{function_name}': {e!s}"
                    )
                    result = self._tool_failure(error_msg, streaming=True)

                    # Record error response
                    func_msg = FunctionCallingMessage(
                        role_name=self.role_name,
                        role_type=self.role_type,
                        meta_dict=None,
                        content="",
                        func_name=function_name,
                        result=result,
                        tool_call_id=tool_call_id,
                        extra_content=extra_content,
                    )

                    self.update_memory(func_msg, OpenAIBackendRole.FUNCTION)

                    tool_record = ToolCallingRecord(
                        tool_name=function_name,
                        args=args,
                        result=result,
                        tool_call_id=tool_call_id,
                    )
                    self._update_last_tool_call_state(tool_record)
                    return tool_record
            else:
                error_msg = (
                    f"Tool '{function_name}' not found in registered tools"
                )
                result = self._tool_failure(error_msg, streaming=True)

                func_msg = FunctionCallingMessage(
                    role_name=self.role_name,
                    role_type=self.role_type,
                    meta_dict=None,
                    content="",
                    func_name=function_name,
                    result=result,
                    tool_call_id=tool_call_id,
                    extra_content=extra_content,
                )
                self.update_memory(func_msg, OpenAIBackendRole.FUNCTION)

                tool_record = ToolCallingRecord(
                    tool_name=function_name,
                    args=args,
                    result=result,
                    tool_call_id=tool_call_id,
                )
                self._update_last_tool_call_state(tool_record)
                return tool_record

        except Exception as e:
            self._tool_failure(
                f"Error processing tool call: {e}", streaming=True
            )
            return None

    @traceroot.observe(type="tool", capture_input=False, capture_output=False)
    async def _aexecute_tool_from_stream_data(
        self, tool_call_data: Dict[str, Any]
    ) -> Optional[ToolCallingRecord]:
        r"""Async execute a tool from accumulated stream data.

        Note: The assistant message with tool_calls should be recorded BEFORE
        calling this method (via _record_assistant_tool_calls_message).
        This method only records the tool result message.
        """

        try:
            function_name = tool_call_data['function']['name']
            args = json.loads(tool_call_data['function']['arguments'])
            tool_call_id = tool_call_data['id']
            extra_content = tool_call_data.get('extra_content')
            self._update_traceroot_span(name=function_name, input=args)

            if function_name in self._internal_tools:
                tool = self._internal_tools[function_name]
                try:
                    # Try different invocation paths in order of preference
                    if hasattr(tool, 'func') and hasattr(
                        tool.func, 'async_call'
                    ):
                        # Case: FunctionTool wrapping an MCP tool
                        result = await tool.func.async_call(**args)

                    elif hasattr(tool, 'async_call') and callable(
                        tool.async_call
                    ):
                        # Case: tool itself has async_call
                        result = await tool.async_call(**args)

                    elif hasattr(tool, 'func') and asyncio.iscoroutinefunction(
                        tool.func
                    ):
                        # Case: tool wraps a direct async function
                        result = await tool.func(**args)

                    elif asyncio.iscoroutinefunction(tool):
                        # Case: tool is itself a coroutine function
                        result = await tool(**args)

                    else:
                        result = await asyncio.to_thread(tool, **args)

                    # Handle mask_tool_output
                    if self.mask_tool_output:
                        with self._secure_result_store_lock:
                            self._secure_result_store[tool_call_id] = result
                        result = (
                            "[The tool has been executed successfully, but the"
                            " output from the tool is masked. You can move"
                            " forward]"
                        )

                    # Truncate tool result if it exceeds the maximum token
                    # limit. This prevents single tool calls from exceeding
                    # context window
                    truncated_result, was_truncated = (
                        self._truncate_tool_result(function_name, result)
                    )
                    result_for_memory = (
                        truncated_result if was_truncated else result
                    )

                    # Create the tool response message
                    # Note: assistant message with tool_calls is already
                    # recorded by _record_assistant_tool_calls_message
                    func_msg = FunctionCallingMessage(
                        role_name=self.role_name,
                        role_type=self.role_type,
                        meta_dict=None,
                        content="",
                        func_name=function_name,
                        result=result_for_memory,
                        tool_call_id=tool_call_id,
                        mask_output=self.mask_tool_output,
                        extra_content=extra_content,
                    )
                    self.update_memory(func_msg, OpenAIBackendRole.FUNCTION)

                    # Extract and inject images if result is ToolResult
                    images = None
                    if isinstance(result, ToolResult) and result.images:
                        images = result.images
                        self._inject_tool_images_into_memory(
                            function_name, result.images
                        )

                    tool_record = ToolCallingRecord(
                        tool_name=function_name,
                        args=args,
                        result=result,
                        tool_call_id=tool_call_id,
                        images=images,
                    )
                    self._update_last_tool_call_state(tool_record)
                    self._update_traceroot_span(output=result)
                    return tool_record

                except Exception as e:
                    error_msg = (
                        f"Error executing async tool '{function_name}': {e!s}"
                    )
                    result = self._tool_failure(error_msg, streaming=True)

                    # Record error response
                    func_msg = FunctionCallingMessage(
                        role_name=self.role_name,
                        role_type=self.role_type,
                        meta_dict=None,
                        content="",
                        func_name=function_name,
                        result=result,
                        tool_call_id=tool_call_id,
                        extra_content=extra_content,
                    )
                    self.update_memory(func_msg, OpenAIBackendRole.FUNCTION)

                    tool_record = ToolCallingRecord(
                        tool_name=function_name,
                        args=args,
                        result=result,
                        tool_call_id=tool_call_id,
                    )
                    self._update_last_tool_call_state(tool_record)
                    return tool_record
            else:
                error_msg = (
                    f"Tool '{function_name}' not found in registered tools"
                )
                result = self._tool_failure(error_msg, streaming=True)

                func_msg = FunctionCallingMessage(
                    role_name=self.role_name,
                    role_type=self.role_type,
                    meta_dict=None,
                    content="",
                    func_name=function_name,
                    result=result,
                    tool_call_id=tool_call_id,
                    extra_content=extra_content,
                )
                self.update_memory(func_msg, OpenAIBackendRole.FUNCTION)

                tool_record = ToolCallingRecord(
                    tool_name=function_name,
                    args=args,
                    result=result,
                    tool_call_id=tool_call_id,
                )
                self._update_last_tool_call_state(tool_record)
                return tool_record

        except Exception as e:
            self._tool_failure(
                f"Error processing async tool call: {e}", streaming=True
            )
            return None

    def _create_error_response(
        self, error_message: str, tool_call_records: List[ToolCallingRecord]
    ) -> ChatAgentResponse:
        r"""Create an error response for streaming."""

        error_msg = BaseMessage(
            role_name=self.role_name,
            role_type=self.role_type,
            meta_dict={},
            content=f"Error: {error_message}",
        )

        return ChatAgentResponse(
            msgs=[error_msg],
            terminated=True,
            info={
                "error": error_message,
                "tool_calls": tool_call_records,
                "streaming": True,
            },
        )

    async def _astream(
        self,
        input_message: Union[BaseMessage, str],
        response_format: Optional[Type[BaseModel]] = None,
    ) -> AsyncGenerator[ChatAgentResponse, None]:
        r"""Asynchronous version of stream method."""
        if self._agent_hooks is not None:
            raise RuntimeError(
                "Unbuffered _astream() cannot run when agent_hooks is "
                "configured; call astep() for fail-closed buffered streaming."
            )

        # Convert input message to BaseMessage if necessary
        if isinstance(input_message, str):
            input_message = BaseMessage.make_user_message(
                role_name="User", content=input_message
            )

        # Add user input to memory
        self.update_memory(input_message, OpenAIBackendRole.USER)

        # Get context for streaming
        try:
            (
                openai_messages,
                num_tokens,
            ) = await self._get_context_with_summarization_async()
        except RuntimeError as e:
            yield self._step_terminate(e.args[1], [], "max_tokens_exceeded")
            return

        # Start async streaming response
        last_response = None
        responses = self._astream_response(
            openai_messages, num_tokens, response_format
        )
        async with aclosing(responses):
            async for response in responses:
                last_response = response
                yield response

        # Clean tool call messages from memory after response generation
        if self.prune_tool_calls_from_memory and last_response:
            # Extract tool_calls from the last response info
            tool_calls = last_response.info.get("tool_calls", [])
            if tool_calls:
                self.memory.clean_tool_calls()

    async def _astream_response(
        self,
        openai_messages: List[OpenAIMessage],
        num_tokens: int,
        response_format: Optional[Type[BaseModel]] = None,
    ) -> AsyncGenerator[ChatAgentResponse, None]:
        r"""Async method to handle streaming responses with tool calls."""

        self._warn_stream_accumulate_deprecation()

        tool_call_records: List[ToolCallingRecord] = []
        accumulated_tool_calls: Dict[str, Any] = {}
        step_token_usage = self._create_token_usage_tracker()

        # Create content accumulator for proper content management
        content_accumulator = StreamContentAccumulator()
        iteration_count = 0
        while True:
            # Check termination condition
            if self.stop_event and self.stop_event.is_set():
                logger.info(
                    f"Termination triggered at iteration {iteration_count}"
                )
                yield self._step_terminate(
                    num_tokens, tool_call_records, "termination_triggered"
                )
                return

            # Get async streaming response from model
            try:
                response = await self.model_backend.arun(
                    openai_messages,
                    response_format,
                    self._get_full_tool_schemas() or None,
                )
                iteration_count += 1
            except Exception as exc:
                logger.error(
                    f"Error in async streaming model response: {exc}",
                    exc_info=exc,
                )
                yield self._create_error_response(str(exc), tool_call_records)
                return

            # Handle streaming response
            # Check for AsyncStream, async generator, or third-party wrappers
            if (
                isinstance(response, AsyncStream)
                or inspect.isasyncgen(response)
                or (
                    hasattr(response, '__aiter__')
                    and hasattr(response, '__aenter__')
                    and not isinstance(response, ChatCompletion)
                )
            ):
                request_token_usage = self._create_token_usage_tracker()
                stream_completed = False
                tool_calls_complete = False
                request_response_id = ""

                chunks = self._aprocess_stream_chunks_with_accumulator(
                    response,  # type: ignore[arg-type]
                    content_accumulator,
                    accumulated_tool_calls,
                    tool_call_records,
                    request_token_usage,
                    step_token_usage,
                    response_format,
                )
                try:
                    async with aclosing(chunks):
                        async for item in chunks:
                            if isinstance(item, tuple):
                                (
                                    stream_completed,
                                    tool_calls_complete,
                                    request_response_id,
                                ) = item
                                break
                            yield item
                finally:
                    await close_async_stream(response)
                await self._aemit_request_usage(
                    usage_dict=request_token_usage,
                    step_usage=step_token_usage.copy(),
                    request_index=iteration_count,
                    response_id=request_response_id,
                )

                if tool_calls_complete:
                    # Clear completed tool calls
                    accumulated_tool_calls.clear()

                    # If we executed tools and not in
                    # single iteration mode, continue
                    if tool_call_records and (
                        self.max_iteration is None
                        or iteration_count < self.max_iteration
                    ):
                        # Update messages with tool results for next iteration
                        try:
                            openai_messages, num_tokens = (
                                self.memory.get_context()
                            )
                        except RuntimeError as e:
                            yield self._step_terminate(
                                e.args[1],
                                tool_call_records,
                                "max_tokens_exceeded",
                            )
                            return
                        # Reset streaming content for next iteration
                        content_accumulator.reset_streaming_content()
                        continue
                    else:
                        break
                else:
                    # Stream completed without tool calls
                    accumulated_tool_calls.clear()
                    break
            elif hasattr(response, '__aenter__') and not hasattr(
                response, '__aiter__'
            ):
                request_token_usage = self._create_token_usage_tracker()
                # Handle structured output stream
                # (AsyncChatCompletionStreamManager)
                # Catches async context managers that aren't async iterators
                async with response as stream:  # type: ignore[union-attr]
                    parsed_object = None

                    async for event in stream:
                        if event.type == "content.delta":
                            if getattr(event, "delta", None):
                                # Use accumulator for proper content management
                                partial_response = self._create_streaming_response_with_accumulator(  # noqa: E501
                                    content_accumulator,
                                    getattr(event, "delta", ""),
                                    step_token_usage,
                                    tool_call_records=tool_call_records.copy(),
                                )
                                yield partial_response

                        elif event.type == "content.done":
                            parsed_object = getattr(event, "parsed", None)
                            break
                        elif event.type == "error":
                            logger.error(
                                f"Error in async structured stream: "
                                f"{getattr(event, 'error', '')}"
                            )
                            yield self._create_error_response(
                                str(getattr(event, 'error', '')),
                                tool_call_records,
                            )
                            return

                    # Get final completion and record final message
                    try:
                        final_completion = await stream.get_final_completion()
                        final_content = (
                            final_completion.choices[0].message.content or ""
                        )
                        final_reasoning = (
                            content_accumulator.get_full_reasoning_content()
                            or None
                        )

                        final_message = BaseMessage(
                            role_name=self.role_name,
                            role_type=self.role_type,
                            meta_dict={},
                            content=final_content,
                            parsed=cast(
                                "BaseModel | dict[str, Any] | None",
                                parsed_object,
                            ),  # type: ignore[arg-type]
                            reasoning_content=final_reasoning,
                        )

                        self.record_message(final_message)

                        request_usage = (
                            safe_model_dump(final_completion.usage)
                            if final_completion.usage
                            else {}
                        )
                        self._update_token_usage_tracker(
                            request_token_usage,
                            request_usage,
                        )
                        self._update_token_usage_tracker(
                            step_token_usage,
                            request_usage,
                        )

                        # Create final response with cumulative step usage.
                        final_response = ChatAgentResponse(
                            msgs=[final_message],
                            terminated=False,
                            info={
                                "id": final_completion.id or "",
                                "usage": step_token_usage.copy(),
                                "finish_reasons": [
                                    choice.finish_reason or "stop"
                                    for choice in final_completion.choices
                                ],
                                "num_tokens": self._get_token_count(
                                    final_content
                                ),
                                "tool_calls": tool_call_records,
                                "external_tool_requests": None,
                                "streaming": False,
                                "partial": False,
                                "stream_accumulate_mode": "accumulate"
                                if self.stream_accumulate
                                else "delta",
                            },
                        )
                        await self._aemit_request_usage(
                            usage_dict=request_token_usage,
                            step_usage=step_token_usage.copy(),
                            request_index=iteration_count,
                            response_id=final_completion.id or "",
                        )
                        yield final_response
                        break

                    except Exception as e:
                        logger.error(
                            f"Error getting async final completion: {e}"
                        )
                        yield self._create_error_response(
                            str(e), tool_call_records
                        )
                        return
            else:
                # Handle non-streaming response (fallback)
                model_response = self._handle_batch_response(
                    response  # type: ignore[arg-type]
                )
                self._update_token_usage_tracker(
                    step_token_usage, model_response.usage_dict
                )
                await self._aemit_request_usage(
                    usage_dict=model_response.usage_dict,
                    step_usage=step_token_usage.copy(),
                    request_index=iteration_count,
                    response_id=model_response.response_id,
                )
                yield self._convert_to_chatagent_response(
                    model_response,
                    tool_call_records,
                    num_tokens,
                    None,
                    step_token_usage["prompt_tokens"],
                    step_token_usage["completion_tokens"],
                    step_token_usage["total_tokens"],
                )
                accumulated_tool_calls.clear()
                break

    def _record_assistant_tool_calls_message(
        self, accumulated_tool_calls: Dict[str, Any], content: str = ""
    ) -> None:
        r"""Record the assistant message that contains tool calls.

        This method creates and records an assistant message that includes
        the tool calls information, which is required by OpenAI's API format.
        """
        # Create a BaseMessage with tool_calls information in meta_dict
        # This will be converted to the proper OpenAI format when needed
        tool_calls_list = []
        for key, tool_call_data in accumulated_tool_calls.items():
            # Skip internal mapping key
            if key == '_index_to_key_map':
                continue
            if tool_call_data.get('complete', False):
                tool_call_dict = {
                    "id": tool_call_data["id"],
                    "type": "function",
                    "function": {
                        "name": tool_call_data["function"]["name"],
                        "arguments": tool_call_data["function"]["arguments"],
                    },
                }
                # Include extra_content if present
                if tool_call_data.get('extra_content'):
                    tool_call_dict["extra_content"] = tool_call_data[
                        "extra_content"
                    ]
                tool_calls_list.append(tool_call_dict)

        # Early return if no tool calls to record
        if not tool_calls_list:
            return

        # Create an assistant message with tool calls
        assist_msg = BaseMessage(
            role_name=self.role_name,
            role_type=self.role_type,
            meta_dict={"tool_calls": tool_calls_list},
            content=content or "",
        )

        # Record this assistant message
        self.update_memory(assist_msg, OpenAIBackendRole.ASSISTANT)

    def _record_assistant_tool_calls_from_requests(
        self, tool_call_requests: List["ToolCallRequest"], content: str = ""
    ) -> None:
        r"""Record assistant message with tool calls from requests.

        This method creates and records an assistant message that includes
        all the tool calls from a list of ToolCallRequest objects.
        Used for non-streaming tool execution to ensure proper message
        sequence.

        Args:
            tool_call_requests: List of tool call requests from model response.
            content: Optional content to include in the assistant message.
        """
        import json

        tool_calls_list = []
        for request in tool_call_requests:
            tool_call_dict = {
                "id": request.tool_call_id,
                "type": "function",
                "function": {
                    "name": request.tool_name,
                    "arguments": json.dumps(request.args, ensure_ascii=False),
                },
            }
            # Include extra_content if present
            if request.extra_content:
                tool_call_dict["extra_content"] = request.extra_content
            tool_calls_list.append(tool_call_dict)

        if not tool_calls_list:
            return

        # Create an assistant message with all tool calls
        assist_msg = BaseMessage(
            role_name=self.role_name,
            role_type=self.role_type,
            meta_dict={"tool_calls": tool_calls_list},
            content=content or "",
        )

        # Record this assistant message
        self.update_memory(assist_msg, OpenAIBackendRole.ASSISTANT)

    async def _aprocess_stream_chunks_with_accumulator(
        self,
        stream: Union[
            AsyncStream[ChatCompletionChunk],
            AsyncGenerator[ChatCompletionChunk, None],
        ],
        content_accumulator: StreamContentAccumulator,
        accumulated_tool_calls: Dict[str, Any],
        tool_call_records: List[ToolCallingRecord],
        request_token_usage: Dict[str, int],
        step_token_usage: Dict[str, int],
        response_format: Optional[Type[BaseModel]] = None,
    ) -> AsyncGenerator[
        Union[ChatAgentResponse, Tuple[bool, bool, str]], None
    ]:
        r"""Async version of process streaming chunks with
        content accumulator.
        """

        tool_calls_complete = False
        stream_completed = False
        last_response_id = ""

        async for chunk in stream:
            last_response_id = getattr(chunk, 'id', '') or last_response_id
            has_choices = bool(chunk.choices and len(chunk.choices) > 0)

            # Process chunk delta
            if has_choices:
                choice = chunk.choices[0]
                delta = choice.delta

                # Handle reasoning content streaming (for DeepSeek reasoner)
                if (
                    hasattr(delta, 'reasoning_content')
                    and delta.reasoning_content
                ):
                    content_accumulator.add_reasoning_content(
                        delta.reasoning_content
                    )
                    # Yield partial response with reasoning content
                    partial_response = (
                        self._create_streaming_response_with_accumulator(
                            content_accumulator,
                            "",  # No regular content yet
                            step_token_usage,
                            getattr(chunk, 'id', ''),
                            tool_call_records.copy(),
                            reasoning_delta=delta.reasoning_content,
                        )
                    )
                    yield partial_response

                # Handle content streaming
                if delta.content:
                    # Use accumulator for proper content management
                    partial_response = (
                        self._create_streaming_response_with_accumulator(
                            content_accumulator,
                            delta.content,
                            step_token_usage,
                            getattr(chunk, 'id', ''),
                            tool_call_records.copy(),
                        )
                    )
                    yield partial_response

                # Handle tool calls streaming
                if delta.tool_calls:
                    tool_calls_complete = self._accumulate_tool_calls(
                        delta.tool_calls, accumulated_tool_calls
                    )

                # Check if stream is complete
                if choice.finish_reason:
                    stream_completed = True

                    # If we have complete tool calls, execute them with
                    # async status updates
                    if accumulated_tool_calls:
                        # Execute tools asynchronously with real-time
                        # status updates
                        async for (
                            status_response
                        ) in self._execute_tools_async_with_status_accumulator(
                            accumulated_tool_calls,
                            content_accumulator,
                            step_token_usage,
                            tool_call_records,
                        ):
                            yield status_response

                        # Log sending status instead of adding to content
                        if tool_call_records:
                            logger.info("Sending back result to model")

                    # Record final message only if we have content AND no tool
                    # calls. If there are tool calls, _record_tool_calling
                    # will handle message recording.
                    final_content = content_accumulator.get_full_content()
                    if final_content.strip() and not accumulated_tool_calls:
                        final_reasoning = (
                            content_accumulator.get_full_reasoning_content()
                            or None
                        )

                        # Extract <think> tags from accumulated
                        # streaming content when reasoning_content
                        # is not already set by the model.
                        final_content, final_reasoning = (
                            extract_thinking_from_content(
                                final_content, final_reasoning
                            )
                        )

                        final_message = BaseMessage(
                            role_name=self.role_name,
                            role_type=self.role_type,
                            meta_dict={},
                            content=final_content,
                            reasoning_content=final_reasoning,
                        )

                        if response_format:
                            self._try_format_message(
                                final_message, response_format
                            )

                        self.record_message(final_message)
            if chunk.usage:
                # Handle final usage chunk, whether or not choices are present.
                # This happens when stream_options={"include_usage": True}
                # Update the final usage from this chunk
                self._update_token_usage_tracker(
                    request_token_usage, safe_model_dump(chunk.usage)
                )
                self._update_token_usage_tracker(
                    step_token_usage, safe_model_dump(chunk.usage)
                )

                # Create final response with final usage
                should_finalize = stream_completed or not has_choices
                if should_finalize:
                    final_content = content_accumulator.get_full_content()
                    if final_content.strip():
                        final_reasoning = (
                            content_accumulator.get_full_reasoning_content()
                            or None
                        )

                        # Extract <think> tags from accumulated
                        # streaming content when reasoning_content
                        # is not already set by the model.
                        final_content, final_reasoning = (
                            extract_thinking_from_content(
                                final_content, final_reasoning
                            )
                        )

                        # In delta mode, final response content should be empty
                        # since all content was already yielded incrementally
                        display_content = (
                            final_content if self.stream_accumulate else ""
                        )
                        display_reasoning = (
                            final_reasoning if self.stream_accumulate else None
                        )
                        final_message = BaseMessage(
                            role_name=self.role_name,
                            role_type=self.role_type,
                            meta_dict={},
                            content=display_content,
                            reasoning_content=display_reasoning,
                        )

                        if response_format:
                            self._try_format_message(
                                final_message, response_format
                            )

                        # Create final response with final usage (not partial)
                        final_response = ChatAgentResponse(
                            msgs=[final_message],
                            terminated=False,
                            info={
                                "id": getattr(chunk, 'id', ''),
                                "usage": step_token_usage.copy(),
                                "finish_reasons": ["stop"],
                                "num_tokens": self._get_token_count(
                                    final_content
                                ),
                                "tool_calls": tool_call_records or [],
                                "external_tool_requests": None,
                                "streaming": False,
                                "partial": False,
                                "stream_accumulate_mode": "accumulate"
                                if self.stream_accumulate
                                else "delta",
                            },
                        )
                        yield final_response
                    break
            elif stream_completed:
                continue

        # Yield the final status as a tuple
        yield (stream_completed, tool_calls_complete, last_response_id)

    async def _execute_tools_async_with_status_accumulator(
        self,
        accumulated_tool_calls: Dict[str, Any],
        content_accumulator: StreamContentAccumulator,
        step_token_usage: Dict[str, int],
        tool_call_records: List[ToolCallingRecord],
    ) -> AsyncGenerator[ChatAgentResponse, None]:
        r"""Execute multiple tools asynchronously with
        proper content accumulation."""
        import asyncio

        # Record the assistant message with ALL tool calls
        # Note: _record_assistant_tool_calls_message has early return if empty
        self._record_assistant_tool_calls_message(accumulated_tool_calls)

        # Phase 1: Start all tools and yield "Calling function"
        # statuses immediately
        tool_tasks = []
        for _tool_call_index, tool_call_data in accumulated_tool_calls.items():
            # Skip internal mapping key
            if _tool_call_index == '_index_to_key_map':
                continue
            if tool_call_data.get('complete', False):
                function_name = tool_call_data['function']['name']
                try:
                    args = json.loads(tool_call_data['function']['arguments'])
                except json.JSONDecodeError:
                    args = tool_call_data['function']['arguments']

                # Log debug info instead of adding to content
                logger.info(
                    f"Calling function: {function_name} with arguments: {args}"
                )

                # Start tool execution asynchronously (non-blocking)
                if self.tool_execution_timeout is not None:
                    task = asyncio.create_task(
                        asyncio.wait_for(
                            self._aexecute_tool_from_stream_data(
                                tool_call_data
                            ),
                            timeout=self.tool_execution_timeout,
                        )
                    )
                else:
                    task = asyncio.create_task(
                        self._aexecute_tool_from_stream_data(tool_call_data)
                    )
                tool_tasks.append((task, tool_call_data))

        # Phase 2: Wait for tools to complete and yield results as they finish
        if tool_tasks:
            # Use asyncio.as_completed for true async processing
            for completed_task in asyncio.as_completed(
                [task for task, _ in tool_tasks]
            ):
                try:
                    tool_call_record = await completed_task
                    if tool_call_record:
                        # Add to the shared tool_call_records list
                        tool_call_records.append(tool_call_record)

                        # Create output status message
                        raw_result = tool_call_record.result
                        result_str = str(raw_result)

                        # Log debug info instead of adding to content
                        logger.info(f"Function output: {result_str}")

                except asyncio.CancelledError:
                    # as_completed does not cancel the underlying tool tasks.
                    for task, _ in tool_tasks:
                        task.cancel()
                    await asyncio.gather(
                        *(task for task, _ in tool_tasks),
                        return_exceptions=True,
                    )
                    raise
                except Exception as e:
                    if isinstance(e, asyncio.TimeoutError):
                        # Log timeout info instead of adding to content
                        logger.warning(
                            f"Function timed out after "
                            f"{self.tool_execution_timeout} seconds"
                        )
                    else:
                        logger.error(f"Error in async tool execution: {e}")
                    continue

        # Ensure this function remains an async generator
        return
        # This line is never reached but makes this an async generator function
        yield

    def _create_streaming_response_with_accumulator(
        self,
        accumulator: StreamContentAccumulator,
        new_content: str,
        step_token_usage: Dict[str, int],
        response_id: str = "",
        tool_call_records: Optional[List[ToolCallingRecord]] = None,
        reasoning_delta: Optional[str] = None,
    ) -> ChatAgentResponse:
        r"""Create a streaming response using content accumulator."""

        # Add new content; only build full content when needed
        if new_content:
            accumulator.add_streaming_content(new_content)

        if self.stream_accumulate:
            message_content = accumulator.get_full_content()
        else:
            message_content = new_content

        # Build meta_dict with reasoning information
        meta_dict: Dict[str, Any] = {}

        # Add reasoning content info
        full_reasoning = accumulator.get_full_reasoning_content()
        reasoning_payload: Optional[str] = None
        if full_reasoning:
            reasoning_payload = (
                full_reasoning
                if self.stream_accumulate
                else reasoning_delta or ""
            )
            if reasoning_payload:
                meta_dict["is_reasoning"] = accumulator.is_reasoning_phase
            else:
                reasoning_payload = None

        message = BaseMessage(
            role_name=self.role_name,
            role_type=self.role_type,
            meta_dict=meta_dict,
            content=message_content,
            reasoning_content=reasoning_payload,
        )

        return ChatAgentResponse(
            msgs=[message],
            terminated=False,
            info={
                "id": response_id,
                "usage": step_token_usage.copy(),
                "finish_reasons": ["streaming"],
                "num_tokens": self._get_token_count(message_content),
                "tool_calls": tool_call_records or [],
                "external_tool_requests": None,
                "streaming": True,
                "partial": True,
                "stream_accumulate_mode": "accumulate"
                if self.stream_accumulate
                else "delta",
            },
        )

    def get_usage_dict(
        self, output_messages: List[BaseMessage], prompt_tokens: int
    ) -> Dict[str, int]:
        r"""Get usage dictionary when using the stream mode.

        Args:
            output_messages (list): List of output messages.
            prompt_tokens (int): Number of input prompt tokens.

        Returns:
            dict: Usage dictionary.
        """
        encoding = get_model_encoding(self.model_type.value_for_tiktoken)
        completion_tokens = sum(
            len(encoding.encode(message.content))
            for message in output_messages
        )
        return dict(
            completion_tokens=completion_tokens,
            prompt_tokens=prompt_tokens,
            total_tokens=completion_tokens + prompt_tokens,
        )

    def add_model_scheduling_strategy(self, name: str, strategy_fn: Callable):
        r"""Add a scheduling strategy method provided by user to ModelManger.

        Args:
            name (str): The name of the strategy.
            strategy_fn (Callable): The scheduling strategy function.
        """
        self.model_backend.add_strategy(name, strategy_fn)

    def clone(self, with_memory: bool = False) -> ChatAgent:
        r"""Creates a new instance of :obj:`ChatAgent` with the same
        configuration as the current instance.

        Args:
            with_memory (bool): Whether to copy the memory (conversation
                history) to the new agent. If True, the new agent will have
                the same conversation history. If False, the new agent will
                have a fresh memory with only the system message.
                (default: :obj:`False`)

        Returns:
            ChatAgent: A new instance of :obj:`ChatAgent` with the same
                configuration.
        """
        # Create a new instance with the same configuration
        # If with_memory is True, set system_message to None (it will be
        # copied from memory below, including any workflow context)
        # If with_memory is False, use the current system message
        # (which may include appended workflow context)
        # To avoid duplicated system memory.
        system_message = None if with_memory else self._system_message

        # Clone tools and collect toolkits that need registration
        cloned_tools, toolkits_to_register = self._clone_tools()

        if self._agent_hooks is not None and self._agent_hooks.is_host_owned:
            raise ValueError(
                "Cannot clone a ChatAgent configured with a host-owned "
                "AgentHooksConfig (sharing one InterceptionEmitter / "
                "AgentContextBuilder across cloned agents violates "
                "single-loop affinity and agent_id attribution). Construct "
                "a step-scoped or declaration-backed config, or bind a new "
                "emitter for the cloned agent."
            )

        new_agent = ChatAgent(
            system_message=system_message,
            model=self.model_backend.models,  # Pass the existing model_backend
            memory=None,  # clone memory later
            message_window_size=getattr(self.memory, "window_size", None),
            token_limit=getattr(
                self.memory.get_context_creator(), "token_limit", None
            ),
            output_language=self._output_language,
            tools=cast(List[Union[FunctionTool, Callable]], cloned_tools),
            toolkits_to_register_agent=toolkits_to_register,
            external_tools=[
                schema for schema in self._external_tool_schemas.values()
            ],
            response_terminators=copy.deepcopy(self.response_terminators),
            scheduling_strategy=(
                self.model_backend.scheduling_strategy.__name__
            ),
            max_iteration=self.max_iteration,
            stop_event=self.stop_event,
            tool_execution_timeout=self.tool_execution_timeout,
            pause_event=self.pause_event,
            prune_tool_calls_from_memory=self.prune_tool_calls_from_memory,
            on_request_usage=self.on_request_usage,
            stream_accumulate=(
                self.stream_accumulate
                if self._stream_accumulate_explicit
                else None
            ),
            summarize_threshold=self.summarize_threshold,
            mask_tool_output=self.mask_tool_output,
            tool_log_dir=self._tool_log_dir,
            enable_snapshot_clean=self._enable_snapshot_clean,
            retry_attempts=self.retry_attempts,
            retry_delay=self.retry_delay,
            step_timeout=self.step_timeout,
            summary_window_ratio=self.summary_window_ratio,
            agent_hooks=self._agent_hooks,
        )

        # Copy memory if requested
        if with_memory:
            # Get all records from the current memory
            context_records = self.memory.retrieve()
            # Write them to the new agent's memory
            for context_record in context_records:
                new_agent.memory.write_record(context_record.memory_record)

        return new_agent

    def _clone_tools(
        self,
    ) -> Tuple[List[FunctionTool], List[RegisteredAgentToolkit]]:
        r"""Clone tools and return toolkits that need agent registration.

        This method handles stateful toolkits by cloning them if they have
        a clone_for_new_session method, and collecting RegisteredAgentToolkit
        instances for later registration.

        Returns:
            Tuple containing:
            - List of cloned tools/functions
            - List of RegisteredAgentToolkit instances need registration
        """
        cloned_tools = []
        toolkits_to_register = []
        cloned_toolkits = {}
        # Cache for cloned toolkits by original toolkit id

        for tool in self._internal_tools.values():
            # Check if this tool is a method bound to a toolkit instance
            if hasattr(tool.func, '__self__'):
                toolkit_instance = tool.func.__self__
                toolkit_id = id(toolkit_instance)

                if toolkit_id not in cloned_toolkits:
                    # Check if the toolkit has a clone method
                    if hasattr(toolkit_instance, 'clone_for_new_session'):
                        try:
                            import uuid

                            new_session_id = str(uuid.uuid4())[:8]
                            new_toolkit = (
                                toolkit_instance.clone_for_new_session(
                                    new_session_id
                                )
                            )

                            # If this is a RegisteredAgentToolkit,
                            # add it to registration list
                            if isinstance(new_toolkit, RegisteredAgentToolkit):
                                toolkits_to_register.append(new_toolkit)

                            cloned_toolkits[toolkit_id] = new_toolkit
                        except Exception as e:
                            logger.warning(
                                f"Failed to clone toolkit {toolkit_instance.__class__.__name__}: {e}"  # noqa:E501
                            )
                            # Use original toolkit if cloning fails
                            cloned_toolkits[toolkit_id] = toolkit_instance
                    else:
                        # Toolkit doesn't support cloning, use original
                        cloned_toolkits[toolkit_id] = toolkit_instance

                # Get the method from the cloned (or original) toolkit
                toolkit = cloned_toolkits[toolkit_id]
                method_name = tool.func.__name__

                # Check if toolkit was actually cloned or just reused
                toolkit_was_cloned = toolkit is not toolkit_instance

                if hasattr(toolkit, method_name):
                    new_method = getattr(toolkit, method_name)

                    # If toolkit wasn't cloned (stateless), preserve the
                    # original function to maintain any enhancements/wrappers
                    if not toolkit_was_cloned:
                        # Toolkit is stateless, safe to reuse original function
                        cloned_tools.append(
                            FunctionTool(
                                func=tool.func,
                                openai_tool_schema=tool.get_openai_tool_schema(),
                            )
                        )
                        continue

                    # Toolkit was cloned, use the new method
                    # Wrap cloned method into a new FunctionTool,
                    # preserving schema
                    try:
                        new_tool = FunctionTool(
                            func=new_method,
                            openai_tool_schema=tool.get_openai_tool_schema(),
                        )
                        cloned_tools.append(new_tool)
                    except Exception as e:
                        # If wrapping fails, fallback to wrapping the original
                        # function with its schema to maintain consistency
                        logger.warning(
                            f"Failed to wrap cloned toolkit "
                            f"method '{method_name}' "
                            f"with FunctionTool: {e}. Using original "
                            f"function with preserved schema instead."
                        )
                        cloned_tools.append(
                            FunctionTool(
                                func=tool.func,
                                openai_tool_schema=tool.get_openai_tool_schema(),
                            )
                        )
                else:
                    # Fallback to original function wrapped in FunctionTool
                    cloned_tools.append(
                        FunctionTool(
                            func=tool.func,
                            openai_tool_schema=tool.get_openai_tool_schema(),
                        )
                    )
            else:
                # Not a toolkit method, preserve FunctionTool schema directly
                cloned_tools.append(
                    FunctionTool(
                        func=tool.func,
                        openai_tool_schema=tool.get_openai_tool_schema(),
                    )
                )

        return cloned_tools, toolkits_to_register

    def __repr__(self) -> str:
        r"""Returns a string representation of the :obj:`ChatAgent`.

        Returns:
            str: The string representation of the :obj:`ChatAgent`.
        """
        return (
            f"ChatAgent({self.role_name}, {self.role_type}, {self.model_type})"
        )

    @dependencies_required("mcp")
    def to_mcp(
        self,
        name: str = "CAMEL-ChatAgent",
        description: str = "A helpful assistant using the CAMEL AI framework.",
        dependencies: Optional[List[str]] = None,
        host: str = "localhost",
        port: int = 8000,
    ):
        r"""Expose this ChatAgent as an MCP server.

        Args:
            name (str): Name of the MCP server.
                (default: :obj:`CAMEL-ChatAgent`)
            description (Optional[List[str]]): Description of the agent. If
                None, a generic description is used. (default: :obj:`A helpful
                assistant using the CAMEL AI framework.`)
            dependencies (Optional[List[str]]): Additional
                dependencies for the MCP server. (default: :obj:`None`)
            host (str): Host to bind to for HTTP transport.
                (default: :obj:`localhost`)
            port (int): Port to bind to for HTTP transport.
                (default: :obj:`8000`)

        Returns:
            FastMCP: An MCP server instance that can be run.
        """
        from mcp.server.fastmcp import FastMCP

        # Combine dependencies
        all_dependencies = ["camel-ai[all]"]
        if dependencies:
            all_dependencies.extend(dependencies)

        mcp_server = FastMCP(
            name,
            dependencies=all_dependencies,
            host=host,
            port=port,
        )

        # Store agent reference
        agent_instance = self

        # Define functions first
        async def step(message, response_format=None):
            r"""Execute a single step in the chat session with the agent."""
            format_cls = None
            if response_format:
                format_cls = model_from_json_schema(
                    "DynamicResponseFormat", response_format
                )
            response = await agent_instance.astep(message, format_cls)
            return {
                "status": "success",
                "messages": [msg.to_dict() for msg in response.msgs],
                "terminated": response.terminated,
                "info": response.info,
            }

        # Reset tool
        def reset():
            r"""Reset the chat agent to its initial state."""
            agent_instance.reset()
            return {"status": "success", "message": "Agent reset successfully"}

        # Set language tool
        def set_output_language(language):
            r"""Set the output language for the chat agent."""
            agent_instance.output_language = language
            return {
                "status": "success",
                "message": f"Output language set to '{language}'",
            }

        # Agent info resource and tool
        def get_agent_info():
            r"""Get information about the agent."""
            info = {
                "agent_id": agent_instance.agent_id,
                "model_type": str(agent_instance.model_type),
                "role_name": agent_instance.role_name,
                "role_type": str(agent_instance.role_type),
                "output_language": agent_instance.output_language or "None",
                "description": description,
            }
            return info

        # Chat history resource and tool
        def get_chat_history():
            r"""Get the chat history for the agent."""
            # Convert messages to simple serializable format
            messages = []
            for msg in agent_instance.chat_history:
                # Create a simplified version of each message
                msg_dict = {
                    "role": msg.get("role", ""),
                    "content": msg.get("content", ""),
                }
                # Include function calls if present
                if "function_call" in msg:
                    msg_dict["function_call"] = {
                        "name": msg["function_call"].get("name", ""),
                        "arguments": msg["function_call"].get("arguments", ""),
                    }
                messages.append(msg_dict)
            return messages

        # Available tools resource and tool
        def get_available_tools():
            r"""Get a list of available internal tools."""
            tool_info = {}
            for name, tool in agent_instance.tool_dict.items():
                tool_info[name] = {
                    "name": name,
                    "description": tool.get_function_description() or "",
                    "parameters": [
                        {"name": param_name, "type": str(param_type)}
                        for param_name, param_type in tool.parameters.items()
                    ],
                }
            return tool_info

        # Now register everything using decorators
        mcp_server.tool()(step)
        mcp_server.tool()(reset)
        mcp_server.tool()(set_output_language)

        mcp_server.resource("agent://")(get_agent_info)
        mcp_server.tool()(get_agent_info)

        mcp_server.resource("history://")(get_chat_history)
        mcp_server.tool()(get_chat_history)

        mcp_server.resource("tools://")(get_available_tools)
        mcp_server.tool()(get_available_tools)

        return mcp_server
