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

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel

from camel.configs import AnthropicConfig
from camel.models import AnthropicModel
from camel.models.anthropic_model import (
    strip_trailing_whitespace_from_messages,
)
from camel.types import ModelType
from camel.utils import AnthropicTokenCounter, BaseTokenCounter

# Skip all tests in this module if the anthropic package is not available.
pytest.importorskip("anthropic", reason="anthropic package is required")


class TravelResponse(BaseModel):
    city: str


def _make_strict_openai_tool(
    name: str,
    properties=None,
    required=None,
):
    properties = properties or {}
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": "Test tool",
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required or [],
            },
            "strict": True,
        },
    }


@pytest.mark.model_backend
@pytest.mark.parametrize(
    "model_type",
    [
        ModelType.CLAUDE_3_7_SONNET,
        ModelType.CLAUDE_SONNET_4_5,
        ModelType.CLAUDE_OPUS_4_5,
        ModelType.CLAUDE_OPUS_4_6,
        ModelType.CLAUDE_OPUS_4_8,
        ModelType.CLAUDE_HAIKU_4_5,
        ModelType.CLAUDE_FABLE_5,
        ModelType.CLAUDE_SONNET_4,
        ModelType.CLAUDE_OPUS_4,
        ModelType.CLAUDE_OPUS_4_1,
    ],
)
def test_anthropic_model(model_type: ModelType):
    model = AnthropicModel(model_type, api_key="dummy_api_key")
    assert model.model_type == model_type
    assert model.model_config_dict == AnthropicConfig().as_dict()
    assert isinstance(model.token_counter, AnthropicTokenCounter)
    assert isinstance(model.model_type.value_for_tiktoken, str)
    assert isinstance(model.model_type.token_limit, int)


def test_claude_opus_4_8_metadata():
    assert ModelType.CLAUDE_OPUS_4_8.is_anthropic
    assert ModelType.CLAUDE_OPUS_4_8.token_limit == 1_000_000


def test_claude_fable_5_metadata():
    assert ModelType.CLAUDE_FABLE_5.value == "claude-fable-5"
    assert ModelType.CLAUDE_FABLE_5.is_anthropic
    assert ModelType.CLAUDE_FABLE_5.token_limit == 1_000_000


def test_anthropic_model_uses_provided_token_counter():
    class DummyTokenCounter(BaseTokenCounter):
        def count_tokens_from_messages(self, messages):
            return 42

        def encode(self, text: str):
            return [1, 2, 3]

        def decode(self, token_ids):
            return "decoded"

    token_counter = DummyTokenCounter()
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        model_config_dict=AnthropicConfig().as_dict(),
        api_key="dummy_api_key",
        token_counter=token_counter,
    )

    assert model.token_counter is token_counter


def test_anthropic_model_cache_control_valid_and_invalid():
    # Valid cache_control values should configure _cache_control_config
    model_config = AnthropicConfig(cache_control="5m").as_dict()
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        model_config_dict=model_config,
        api_key="dummy_api_key",
    )
    assert model._cache_control_config == {
        "type": "ephemeral",
        "ttl": "5m",
    }

    # Invalid cache_control should raise ValueError
    with pytest.raises(ValueError):
        invalid_config = AnthropicConfig(cache_control="10m").as_dict()
        AnthropicModel(
            ModelType.CLAUDE_HAIKU_4_5,
            model_config_dict=invalid_config,
            api_key="dummy_api_key",
        )


def test_anthropic_model_cache_control_from_config():
    model_config = AnthropicConfig(cache_control="1h").as_dict()
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        model_config_dict=model_config,
        api_key="dummy_api_key",
    )
    assert model._cache_control_config == {
        "type": "ephemeral",
        "ttl": "1h",
    }


def test_anthropic_config_thinking_and_output_config():
    """Test Anthropic thinking-related config fields."""
    config = AnthropicConfig(
        thinking={"type": "adaptive"},
        output_config={"effort": "medium"},
    ).as_dict()

    assert config["thinking"] == {"type": "adaptive"}
    assert config["output_config"] == {"effort": "medium"}


def test_anthropic_model_stream_property():
    model_stream = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        model_config_dict={"stream": True},
        api_key="dummy_api_key",
    )
    assert model_stream.stream is True

    model_non_stream = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        model_config_dict={"stream": False},
        api_key="dummy_api_key",
    )
    assert model_non_stream.stream is False


def test_strip_trailing_whitespace_empty_messages():
    """Test that empty message list returns empty list."""
    result = strip_trailing_whitespace_from_messages([])
    assert result == []


def test_strip_trailing_whitespace_string_content():
    """Test stripping whitespace from string content."""
    messages = [
        {"role": "user", "content": "Hello world   "},
        {"role": "assistant", "content": "Hi there\n\n"},
    ]
    result = strip_trailing_whitespace_from_messages(messages)

    assert result[0]["content"] == "Hello world"
    assert result[1]["content"] == "Hi there"
    # Original should not be modified
    assert messages[0]["content"] == "Hello world   "


def test_strip_trailing_whitespace_list_content_with_dict():
    """Test stripping whitespace from list content with dict parts."""
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Hello   "},
                {
                    "type": "image_url",
                    "image_url": {"url": "http://example.com"},
                },
            ],
        }
    ]
    result = strip_trailing_whitespace_from_messages(messages)

    assert result[0]["content"][0]["text"] == "Hello"
    # Non-text parts should remain unchanged
    assert result[0]["content"][1]["type"] == "image_url"


def test_strip_trailing_whitespace_list_content_with_strings():
    """Test stripping whitespace from list content with string parts."""
    messages = [{"role": "user", "content": ["Hello   ", "World  \n"]}]
    result = strip_trailing_whitespace_from_messages(messages)

    assert result[0]["content"][0] == "Hello"
    assert result[0]["content"][1] == "World"


def test_strip_trailing_whitespace_none_content():
    """Test handling of None content."""
    messages = [{"role": "user", "content": None}]
    result = strip_trailing_whitespace_from_messages(messages)

    assert result[0]["content"] is None


def test_convert_openai_to_anthropic_system_message():
    """Test conversion of system message."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )
    messages = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Hello"},
    ]

    system_msg, anthropic_msgs = model._convert_openai_to_anthropic_messages(
        messages
    )

    assert system_msg == "You are a helpful assistant."
    assert len(anthropic_msgs) == 1
    assert anthropic_msgs[0]["role"] == "user"
    assert anthropic_msgs[0]["content"] == "Hello"


def test_convert_openai_to_anthropic_system_message_list_content():
    """Test conversion of system message with list content."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )
    messages = [
        {
            "role": "system",
            "content": [
                {"type": "text", "text": "You are helpful."},
                "Be concise.",
            ],
        },
        {"role": "user", "content": "Hello"},
    ]

    system_msg, _anthropic_msgs = model._convert_openai_to_anthropic_messages(
        messages
    )

    assert system_msg == "You are helpful.\nBe concise."


def test_convert_openai_to_anthropic_tool_calls():
    """Test conversion of assistant message with tool calls."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )
    messages = [
        {
            "role": "assistant",
            "content": "Let me search for that.",
            "tool_calls": [
                {
                    "id": "call_123",
                    "function": {
                        "name": "search",
                        "arguments": '{"query": "test"}',
                    },
                }
            ],
        }
    ]

    _, anthropic_msgs = model._convert_openai_to_anthropic_messages(messages)

    assert len(anthropic_msgs) == 1
    assert anthropic_msgs[0]["role"] == "assistant"
    content = anthropic_msgs[0]["content"]
    assert len(content) == 2
    assert content[0]["type"] == "text"
    assert content[0]["text"] == "Let me search for that."
    assert content[1]["type"] == "tool_use"
    assert content[1]["id"] == "call_123"
    assert content[1]["name"] == "search"
    assert content[1]["input"] == {"query": "test"}


def test_convert_openai_to_anthropic_tool_response():
    """Test conversion of tool response message."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )
    messages = [
        {
            "role": "tool",
            "tool_call_id": "call_123",
            "content": "Search results: found 5 items",
        }
    ]

    _, anthropic_msgs = model._convert_openai_to_anthropic_messages(messages)

    assert len(anthropic_msgs) == 1
    assert anthropic_msgs[0]["role"] == "user"
    content = anthropic_msgs[0]["content"]
    assert len(content) == 1
    assert content[0]["type"] == "tool_result"
    assert content[0]["tool_use_id"] == "call_123"
    assert content[0]["content"] == "Search results: found 5 items"


def test_convert_anthropic_response_text_only():
    """Test conversion of text-only response."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    mock_response = MagicMock()
    mock_response.content = [
        SimpleNamespace(type="text", text="Hello, how can I help?")
    ]
    mock_response.stop_reason = "end_turn"
    mock_response.id = "msg_123"
    mock_response.usage = MagicMock()
    mock_response.usage.input_tokens = 10
    mock_response.usage.output_tokens = 5

    result = model._convert_anthropic_to_openai_response(
        mock_response, "claude-haiku-4-5"
    )

    assert result.choices[0].message.content == "Hello, how can I help?"
    assert result.choices[0].message.role == "assistant"
    assert result.choices[0].finish_reason == "stop"
    assert result.usage.prompt_tokens == 10
    assert result.usage.completion_tokens == 5
    assert result.usage.total_tokens == 15


def test_convert_anthropic_response_preserves_cache_usage_fields():
    """Test conversion preserves Anthropic prompt cache usage fields."""
    model = AnthropicModel(
        ModelType.CLAUDE_SONNET_4_5,
        api_key="dummy_api_key",
    )

    mock_response = MagicMock()
    mock_response.content = [{"type": "text", "text": "cached"}]
    mock_response.stop_reason = "end_turn"
    mock_response.id = "msg_cached"
    mock_response.usage = MagicMock()
    mock_response.usage.input_tokens = 20
    mock_response.usage.output_tokens = 6
    mock_response.usage.cache_read_input_tokens = 12
    mock_response.usage.cache_creation_input_tokens = 8
    mock_response.usage.cache_creation = {
        "ephemeral_5m_input_tokens": 5,
        "ephemeral_1h_input_tokens": 3,
    }

    result = model._convert_anthropic_to_openai_response(
        mock_response, "claude-haiku-4-5"
    )

    assert result.usage.prompt_tokens == 20
    assert result.usage.completion_tokens == 6
    assert result.usage.total_tokens == 26
    assert result.usage.cache_read_input_tokens == 12
    assert result.usage.cache_creation_input_tokens == 8
    assert result.usage.cache_creation == {
        "ephemeral_5m_input_tokens": 5,
        "ephemeral_1h_input_tokens": 3,
    }


def test_convert_anthropic_response_with_tool_use():
    """Test conversion of response with tool use."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    mock_response = MagicMock()
    mock_response.content = [
        SimpleNamespace(type="text", text="I'll search for that."),
        SimpleNamespace(
            type="tool_use",
            id="tool_123",
            name="search",
            input={"query": "test"},
        ),
    ]
    mock_response.stop_reason = "tool_use"
    mock_response.id = "msg_123"
    mock_response.usage = MagicMock()
    mock_response.usage.input_tokens = 10
    mock_response.usage.output_tokens = 5

    result = model._convert_anthropic_to_openai_response(
        mock_response, "claude-haiku-4-5"
    )

    assert result.choices[0].message.content == "I'll search for that."
    assert result.choices[0].finish_reason == "tool_calls"
    tool_calls = result.choices[0].message.tool_calls
    assert len(tool_calls) == 1
    assert tool_calls[0].id == "tool_123"
    assert tool_calls[0].type == "function"
    assert tool_calls[0].function.name == "search"


def test_convert_anthropic_response_with_thinking_blocks():
    """Test conversion of Anthropic thinking blocks."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    mock_response = MagicMock()
    mock_response.content = [
        {
            "type": "thinking",
            "thinking": "I should inspect the data first.",
            "signature": "sig_123",
        },
        {"type": "redacted_thinking", "data": "opaque"},
        {"type": "text", "text": "The answer is 42."},
        {
            "type": "tool_use",
            "id": "tool_123",
            "name": "search",
            "input": {"query": "test"},
        },
    ]
    mock_response.stop_reason = "tool_use"
    mock_response.id = "msg_thinking"
    mock_response.usage = MagicMock()
    mock_response.usage.input_tokens = 10
    mock_response.usage.output_tokens = 5

    result = model._convert_anthropic_to_openai_response(
        mock_response, "claude-haiku-4-5"
    )

    message = result.choices[0].message
    assert message.content == "The answer is 42."
    assert message.reasoning_content == "I should inspect the data first."
    assert message.anthropic_thinking_blocks == [
        {
            "type": "thinking",
            "thinking": "I should inspect the data first.",
            "signature": "sig_123",
        },
        {"type": "redacted_thinking", "data": "opaque"},
    ]
    assert model._tool_call_thinking_blocks["tool_123"] == [
        {
            "type": "thinking",
            "thinking": "I should inspect the data first.",
            "signature": "sig_123",
        },
        {"type": "redacted_thinking", "data": "opaque"},
    ]
    assert message.tool_calls[0].extra_content == {
        "anthropic_thinking_blocks": [
            {
                "type": "thinking",
                "thinking": "I should inspect the data first.",
                "signature": "sig_123",
            },
            {"type": "redacted_thinking", "data": "opaque"},
        ]
    }


def test_convert_openai_to_anthropic_reuses_tool_call_thinking_blocks():
    """Test tool-use continuation includes tool call thinking blocks."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_123",
                    "function": {
                        "name": "search",
                        "arguments": '{"query": "test"}',
                    },
                    "extra_content": {
                        "anthropic_thinking_blocks": [
                            {
                                "type": "thinking",
                                "thinking": "Need this tool.",
                                "signature": "sig_123",
                            }
                        ]
                    },
                }
            ],
        }
    ]

    _, anthropic_msgs = model._convert_openai_to_anthropic_messages(messages)

    content = anthropic_msgs[0]["content"]
    assert content[0] == {
        "type": "thinking",
        "thinking": "Need this tool.",
        "signature": "sig_123",
    }
    assert content[1]["type"] == "tool_use"
    assert content[1]["id"] == "call_123"


def test_convert_anthropic_response_stop_reasons():
    """Test conversion of different stop reasons."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    stop_reason_mapping = {
        "end_turn": "stop",
        "max_tokens": "length",
        "stop_sequence": "stop",
        "tool_use": "tool_calls",
        # A safety refusal must map to the OpenAI vocabulary, not leak raw.
        "refusal": "content_filter",
    }

    for anthropic_reason, openai_reason in stop_reason_mapping.items():
        mock_response = MagicMock()
        mock_response.content = []
        mock_response.stop_reason = anthropic_reason
        mock_response.id = "msg_123"
        mock_response.usage = MagicMock()
        mock_response.usage.input_tokens = 0
        mock_response.usage.output_tokens = 0

        result = model._convert_anthropic_to_openai_response(
            mock_response, "claude-haiku-4-5"
        )
        assert result.choices[0].finish_reason == openai_reason


def test_convert_tools_none():
    """Test conversion of None tools."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    result = model._convert_openai_tools_to_anthropic(None)
    assert result is None


def test_convert_tools_empty():
    """Test conversion of empty tools list."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    result = model._convert_openai_tools_to_anthropic([])
    assert result is None


def test_convert_tools_basic():
    """Test basic tool conversion."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    openai_tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Get the weather for a location",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "location": {"type": "string"},
                    },
                    "required": ["location"],
                },
            },
        }
    ]

    result = model._convert_openai_tools_to_anthropic(openai_tools)

    assert len(result) == 1
    assert result[0]["name"] == "get_weather"
    assert result[0]["description"] == "Get the weather for a location"
    assert result[0]["input_schema"]["type"] == "object"


def test_convert_tools_preserves_strict_flag():
    """Test tool conversion preserves the strict field."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    openai_tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Get weather",
                "parameters": {},
                "strict": False,
            },
        }
    ]

    result = model._convert_openai_tools_to_anthropic(openai_tools)

    assert result[0]["strict"] is False


def test_convert_tools_preserves_strict_within_anthropic_limits():
    """Strict mode remains enabled when the request is within limits."""
    model = AnthropicModel(
        "claude-sonnet-5",
        api_key="dummy_api_key",
    )
    openai_tools = [
        _make_strict_openai_tool(f"tool_{index}") for index in range(20)
    ]

    result = model._convert_openai_tools_to_anthropic(openai_tools)

    assert result is not None
    assert all(tool["strict"] is True for tool in result)


def test_convert_tools_disables_strict_above_anthropic_tool_limit(caplog):
    """All tools remain available when strict tool count exceeds 20."""
    model = AnthropicModel(
        "claude-sonnet-5",
        api_key="dummy_api_key",
    )
    openai_tools = [
        _make_strict_openai_tool(f"tool_{index}") for index in range(21)
    ]

    result = model._convert_openai_tools_to_anthropic(openai_tools)

    assert result is not None
    assert len(result) == 21
    assert all(tool["strict"] is False for tool in result)
    assert all(tool["function"]["strict"] is True for tool in openai_tools)
    assert "21 strict tools (maximum 20)" in caplog.text


def test_convert_tools_disables_strict_above_anthropic_union_limit():
    """Union-heavy schemas fall back to non-strict tool use."""
    model = AnthropicModel(
        ModelType.CLAUDE_FABLE_5,
        api_key="dummy_api_key",
    )
    properties = {
        f"value_{index}": {"anyOf": [{"type": "string"}, {"type": "null"}]}
        for index in range(17)
    }
    openai_tools = [
        _make_strict_openai_tool(
            "union_heavy_tool", properties, list(properties)
        )
    ]

    result = model._convert_openai_tools_to_anthropic(openai_tools)

    assert result is not None
    assert result[0]["strict"] is False


def test_convert_tools_disables_strict_above_anthropic_optional_limit():
    """Schemas with too many optional parameters use non-strict tools."""
    model = AnthropicModel(
        ModelType.CLAUDE_FABLE_5,
        api_key="dummy_api_key",
    )
    properties = {f"value_{index}": {"type": "string"} for index in range(25)}
    openai_tools = [
        _make_strict_openai_tool("optional_heavy_tool", properties)
    ]

    result = model._convert_openai_tools_to_anthropic(openai_tools)

    assert result is not None
    assert result[0]["strict"] is False


def test_convert_stream_chunk_message_start():
    """Test conversion of message_start chunk."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    mock_chunk = MagicMock()
    mock_chunk.type = "message_start"
    mock_chunk.message = MagicMock()
    mock_chunk.message.id = "msg_123"

    tool_call_index = {}
    result = model._convert_anthropic_stream_to_openai_chunk(
        mock_chunk, "claude-haiku-4-5", tool_call_index
    )

    assert result.id == "msg_123"
    assert result.choices[0].delta.content is None
    assert result.choices[0].finish_reason is None


def test_convert_stream_chunk_message_start_preserves_cache_usage():
    """Test message_start chunk conversion preserves prompt cache usage."""
    model = AnthropicModel(
        ModelType.CLAUDE_SONNET_4_5,
        api_key="dummy_api_key",
    )

    mock_chunk = MagicMock()
    mock_chunk.type = "message_start"
    mock_chunk.message = MagicMock()
    mock_chunk.message.id = "msg_cached"
    mock_chunk.message.usage = MagicMock()
    mock_chunk.message.usage.input_tokens = 30
    mock_chunk.message.usage.output_tokens = 0
    mock_chunk.message.usage.cache_read_input_tokens = 18

    tool_call_index = {}
    result = model._convert_anthropic_stream_to_openai_chunk(
        mock_chunk, "claude-haiku-4-5", tool_call_index
    )

    assert result.usage.prompt_tokens == 30
    assert result.usage.completion_tokens == 0
    assert result.usage.total_tokens == 30
    assert result.usage.cache_read_input_tokens == 18


def test_convert_stream_chunk_content_block_delta_text():
    """Test conversion of text content_block_delta chunk."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    mock_chunk = MagicMock()
    mock_chunk.type = "content_block_delta"
    mock_chunk.delta = MagicMock()
    mock_chunk.delta.type = "text_delta"
    mock_chunk.delta.text = "Hello"

    tool_call_index = {}
    result = model._convert_anthropic_stream_to_openai_chunk(
        mock_chunk, "claude-haiku-4-5", tool_call_index
    )

    assert result.choices[0].delta.content == "Hello"


def test_convert_stream_chunk_content_block_delta_thinking():
    """Test conversion of thinking_delta chunks."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    thinking_state = {}

    mock_chunk = SimpleNamespace(
        type="content_block_delta",
        index=0,
        delta=SimpleNamespace(
            type="thinking_delta",
            thinking="Let me reason.",
        ),
    )

    tool_call_index = {}
    result = model._convert_anthropic_stream_to_openai_chunk(
        mock_chunk,
        "claude-haiku-4-5",
        tool_call_index,
        thinking_state=thinking_state,
    )

    assert result.choices[0].delta.reasoning_content == "Let me reason."

    mock_signature_chunk = SimpleNamespace(
        type="content_block_delta",
        index=0,
        delta=SimpleNamespace(
            type="signature_delta",
            signature="sig_123",
        ),
    )

    model._convert_anthropic_stream_to_openai_chunk(
        mock_signature_chunk,
        "claude-haiku-4-5",
        tool_call_index,
        thinking_state=thinking_state,
    )

    mock_stop_chunk = SimpleNamespace(type="content_block_stop", index=0)

    model._convert_anthropic_stream_to_openai_chunk(
        mock_stop_chunk,
        "claude-haiku-4-5",
        tool_call_index,
        thinking_state=thinking_state,
    )

    assert thinking_state["thinking_blocks"] == [
        {
            "type": "thinking",
            "thinking": "Let me reason.",
            "signature": "sig_123",
        }
    ]


def test_convert_stream_tool_use_start_includes_thinking_blocks():
    """Test streamed tool calls carry thinking blocks in extra_content."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    mock_chunk = SimpleNamespace(
        type="content_block_start",
        index=1,
        content_block=SimpleNamespace(
            type="tool_use",
            id="tool_123",
            name="search",
        ),
    )

    thinking_state = {
        "thinking_blocks": [
            {
                "type": "thinking",
                "thinking": "Use a search tool.",
                "signature": "sig_123",
            }
        ]
    }
    tool_call_index = {}

    result = model._convert_anthropic_stream_to_openai_chunk(
        mock_chunk,
        "claude-haiku-4-5",
        tool_call_index,
        thinking_state=thinking_state,
    )

    tool_call = result.choices[0].delta.tool_calls[0]
    assert tool_call.extra_content == {
        "anthropic_thinking_blocks": [
            {
                "type": "thinking",
                "thinking": "Use a search tool.",
                "signature": "sig_123",
            }
        ]
    }
    assert model._tool_call_thinking_blocks["tool_123"] == [
        {
            "type": "thinking",
            "thinking": "Use a search tool.",
            "signature": "sig_123",
        }
    ]


def test_convert_stream_chunk_tool_use_start():
    """Test conversion of tool_use content_block_start chunk."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    mock_chunk = SimpleNamespace(
        type="content_block_start",
        content_block=SimpleNamespace(
            type="tool_use",
            id="tool_123",
            name="search",
        ),
    )

    tool_call_index = {}
    result = model._convert_anthropic_stream_to_openai_chunk(
        mock_chunk, "claude-haiku-4-5", tool_call_index
    )

    assert result.choices[0].delta.tool_calls is not None
    tool_calls = result.choices[0].delta.tool_calls
    assert len(tool_calls) == 1
    assert tool_calls[0].id == "tool_123"
    assert tool_calls[0].function.name == "search"
    assert tool_calls[0].index == 0
    # Check that index was recorded
    assert tool_call_index["tool_123"] == 0


def test_convert_stream_chunk_tool_use_delta():
    """Test conversion of tool_use input_json_delta chunk."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    # Create mock with spec to avoid MagicMock auto-creating attributes
    mock_chunk = MagicMock()
    mock_chunk.type = "content_block_delta"
    mock_chunk.index = 0

    # Create delta mock without 'text' attribute
    mock_delta = MagicMock(spec=["type", "partial_json"])
    mock_delta.type = "input_json_delta"
    mock_delta.partial_json = '{"query":'
    mock_chunk.delta = mock_delta

    tool_call_index = {"tool_123": 0}
    result = model._convert_anthropic_stream_to_openai_chunk(
        mock_chunk, "claude-haiku-4-5", tool_call_index
    )

    assert result.choices[0].delta.tool_calls is not None
    tool_calls = result.choices[0].delta.tool_calls
    assert tool_calls[0].function.arguments == '{"query":'


def test_convert_stream_chunk_message_delta_stop():
    """Test conversion of message_delta chunk with stop reason."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    mock_chunk = MagicMock()
    mock_chunk.type = "message_delta"
    mock_chunk.delta = MagicMock()
    mock_chunk.delta.stop_reason = "end_turn"

    tool_call_index = {}
    result = model._convert_anthropic_stream_to_openai_chunk(
        mock_chunk, "claude-haiku-4-5", tool_call_index
    )

    assert result.choices[0].finish_reason == "stop"


def test_convert_stream_chunk_message_delta_refusal():
    """A streaming safety refusal must surface as content_filter.

    Without the mapping the message_delta chunk carries finish_reason=None
    and message_stop coerces it to "stop", so the refusal reads as a normal
    completion.
    """
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    mock_chunk = MagicMock()
    mock_chunk.type = "message_delta"
    mock_chunk.delta = MagicMock()
    mock_chunk.delta.stop_reason = "refusal"

    tool_call_index = {}
    result = model._convert_anthropic_stream_to_openai_chunk(
        mock_chunk, "claude-haiku-4-5", tool_call_index
    )

    assert result.choices[0].finish_reason == "content_filter"


def test_convert_stream_chunk_message_stop():
    """Test conversion of message_stop chunk."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    mock_chunk = MagicMock()
    mock_chunk.type = "message_stop"

    tool_call_index = {}
    result = model._convert_anthropic_stream_to_openai_chunk(
        mock_chunk, "claude-haiku-4-5", tool_call_index
    )

    assert result.choices[0].finish_reason == "stop"


def test_build_output_config():
    """Test output_config generation for structured outputs."""
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )

    output_config = model._build_output_config(TravelResponse)

    assert output_config["format"]["type"] == "json_schema"
    schema = output_config["format"]["schema"]
    assert schema["type"] == "object"
    assert "city" in schema["properties"]


def test_run_passes_output_config_tool_choice_and_extra_fields():
    """Test Anthropic request payload for structured outputs with tools."""
    mock_client = MagicMock()
    mock_async_client = MagicMock()

    mock_response = MagicMock()
    mock_response.content = [{"type": "text", "text": '{"city":"Kyoto"}'}]
    mock_response.stop_reason = "end_turn"
    mock_response.id = "msg_structured"
    mock_response.usage = MagicMock()
    mock_response.usage.input_tokens = 12
    mock_response.usage.output_tokens = 4
    mock_client.messages.create.return_value = mock_response

    config = AnthropicConfig(
        max_tokens=128,
        tool_choice={"type": "auto"},
        thinking={"type": "adaptive"},
        output_config={"effort": "medium"},
        extra_headers={"x-test-header": "1"},
        extra_body={
            "existing": True,
            "output_config": {"format": {"type": "json_schema", "schema": {}}},
        },
    ).as_dict()

    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        model_config_dict=config,
        api_key="dummy_api_key",
        client=mock_client,
        async_client=mock_async_client,
    )

    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Get weather",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "location": {"type": "string"},
                    },
                    "required": ["location"],
                },
                "strict": True,
            },
        }
    ]

    result = model._run(
        messages=[{"role": "user", "content": "Plan a trip"}],
        response_format=TravelResponse,
        tools=tools,
    )

    request_kwargs = mock_client.messages.create.call_args.kwargs

    assert request_kwargs["tool_choice"] == {"type": "auto"}
    assert request_kwargs["thinking"] == {"type": "adaptive"}
    assert request_kwargs["extra_headers"] == {"x-test-header": "1"}
    assert request_kwargs["extra_body"]["existing"] is True
    assert "output_config" not in request_kwargs["extra_body"]
    assert request_kwargs["output_config"]["effort"] == "medium"
    assert request_kwargs["output_config"]["format"]["type"] == "json_schema"
    assert request_kwargs["tools"][0]["strict"] is True
    assert result.choices[0].message.content == '{"city":"Kyoto"}'


def test_run_rejects_forced_tool_choice_with_thinking():
    """Test Anthropic thinking rejects forced tool_choice with tools."""
    mock_client = MagicMock()
    mock_async_client = MagicMock()

    config = AnthropicConfig(
        max_tokens=128,
        tool_choice={"type": "any"},
        thinking={"type": "enabled", "budget_tokens": 1024},
    ).as_dict()

    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        model_config_dict=config,
        api_key="dummy_api_key",
        client=mock_client,
        async_client=mock_async_client,
    )

    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Get weather",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]

    with pytest.raises(ValueError, match="extended thinking with tools"):
        model._run(
            messages=[{"role": "user", "content": "Plan a trip"}],
            tools=tools,
        )


@pytest.mark.asyncio
async def test_arun_passes_output_config_tool_choice_and_extra_fields():
    """Test async Anthropic request payload for structured outputs."""
    mock_client = MagicMock()
    mock_async_client = MagicMock()

    mock_response = MagicMock()
    mock_response.content = [{"type": "text", "text": '{"city":"Kyoto"}'}]
    mock_response.stop_reason = "end_turn"
    mock_response.id = "msg_structured_async"
    mock_response.usage = MagicMock()
    mock_response.usage.input_tokens = 7
    mock_response.usage.output_tokens = 3
    mock_async_client.messages.create = AsyncMock(return_value=mock_response)

    config = AnthropicConfig(
        max_tokens=128,
        tool_choice={"type": "auto"},
        thinking={"type": "adaptive"},
        output_config={"effort": "low"},
        extra_headers={"x-test-header": "1"},
        extra_body={"existing": True},
    ).as_dict()

    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        model_config_dict=config,
        api_key="dummy_api_key",
        client=mock_client,
        async_client=mock_async_client,
    )

    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Get weather",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "location": {
                            "type": "string",
                            "minLength": 3,
                        },
                    },
                    "required": ["location"],
                },
                "strict": True,
            },
        }
    ]

    await model._arun(
        messages=[{"role": "user", "content": "Plan a trip"}],
        response_format=TravelResponse,
        tools=tools,
    )

    request_kwargs = mock_async_client.messages.create.call_args.kwargs

    assert request_kwargs["tool_choice"] == {"type": "auto"}
    assert request_kwargs["thinking"] == {"type": "adaptive"}
    assert request_kwargs["extra_headers"] == {"x-test-header": "1"}
    assert request_kwargs["extra_body"]["existing"] is True
    assert request_kwargs["output_config"]["effort"] == "low"
    assert request_kwargs["output_config"]["format"]["type"] == "json_schema"
    output_schema = request_kwargs["output_config"]["format"]["schema"]
    assert output_schema["additionalProperties"] is False
    assert "city" in output_schema["properties"]
    assert (
        request_kwargs["tools"][0]["input_schema"]["properties"]["location"][
            "description"
        ]
        == "{minLength: 3}"
    )


def test_convert_openai_image_url_parts_to_anthropic_image_blocks():
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        api_key="dummy_api_key",
    )
    openai_messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Compare these two images"},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": "data:image/png;base64,aGVsbG8=",
                        "detail": "auto",
                    },
                },
                {
                    "type": "image_url",
                    "image_url": {
                        "url": "https://example.com/cat.jpeg",
                    },
                },
                "Trailing note",
            ],
        }
    ]

    _, converted = model._convert_openai_to_anthropic_messages(openai_messages)
    assert len(converted) == 1
    blocks = converted[0]["content"]
    assert blocks[0] == {"type": "text", "text": "Compare these two images"}
    assert blocks[1] == {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/png",
            "data": "aGVsbG8=",
        },
    }
    assert blocks[2] == {
        "type": "image",
        "source": {
            "type": "url",
            "url": "https://example.com/cat.jpeg",
        },
    }
    assert blocks[3] == {"type": "text", "text": "Trailing note"}


def test_anthropic_model_run_with_base_message_image_list():
    from PIL import Image

    from camel.messages import BaseMessage

    client = MagicMock()
    client.messages.create.return_value = SimpleNamespace(
        id="msg_img",
        model="claude-haiku-4-5",
        content=[SimpleNamespace(type="text", text="red square")],
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=10, output_tokens=3),
    )
    model = AnthropicModel(
        ModelType.CLAUDE_HAIKU_4_5,
        model_config_dict={"max_tokens": 64},
        api_key="dummy_api_key",
        client=client,
    )
    msg = BaseMessage.make_user_message(
        "user",
        "What is in this image?",
        image_list=[Image.new("RGB", (4, 4), "red")],
    )
    model._run([msg.to_openai_user_message()])

    sent_content = client.messages.create.call_args.kwargs["messages"][0][
        "content"
    ]
    assert sent_content[0]["type"] == "text"
    assert sent_content[1]["type"] == "image"
    assert sent_content[1]["source"]["type"] == "base64"
    assert sent_content[1]["source"]["media_type"] == "image/png"
    assert len(sent_content[1]["source"]["data"]) > 0
