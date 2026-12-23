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

from unittest.mock import MagicMock, patch

import httpx
import pytest
from pydantic import BaseModel

from camel.agents import ChatAgent
from camel.configs import ChatGPTConfig
from camel.models import OpenAIModel
from camel.models.stub_model import StubTokenCounter
from camel.types import ModelType
from camel.utils import OpenAITokenCounter


@pytest.mark.model_backend
@pytest.mark.parametrize(
    "model_type",
    [
        ModelType.GPT_3_5_TURBO,
        ModelType.GPT_4,
        ModelType.GPT_4_TURBO,
        ModelType.GPT_4O,
        ModelType.GPT_4O_MINI,
        ModelType.O1,
        ModelType.O1_PREVIEW,
        ModelType.O1_MINI,
        ModelType.GPT_4_5_PREVIEW,
        ModelType.GPT_5,
        ModelType.O3,
        ModelType.O3_PRO,
        ModelType.O3_MINI,
        ModelType.O4_MINI,
        ModelType.GPT_4_1,
        ModelType.GPT_4_1_MINI,
        ModelType.GPT_4_1_NANO,
        ModelType.GPT_6_LUNA,
    ],
)
def test_openai_model(model_type: ModelType):
    model = OpenAIModel(model_type)
    assert model.model_type == model_type
    assert model.model_config_dict == ChatGPTConfig().as_dict()
    assert isinstance(model.token_counter, OpenAITokenCounter)
    assert isinstance(model.model_type.value_for_tiktoken, str)
    assert isinstance(model.model_type.token_limit, int)


def test_prompt_cache_key_passed_to_api():
    """Test that prompt_cache_key is passed to the OpenAI API when set."""
    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client

        # Create mock response
        mock_response = MagicMock()
        mock_response.id = "test-id"
        mock_response.choices = [MagicMock()]
        mock_response.choices[0].message.content = "Hello"
        mock_response.choices[0].finish_reason = "stop"
        mock_response.usage = MagicMock()
        mock_response.usage.prompt_tokens = 10
        mock_response.usage.completion_tokens = 5
        mock_response.usage.total_tokens = 15

        mock_client.chat.completions.create.return_value = mock_response

        # Test with explicit prompt_cache_key
        config = ChatGPTConfig(prompt_cache_key="my-cache-key").as_dict()
        model = OpenAIModel(
            model_type=ModelType.GPT_4O_MINI,
            model_config_dict=config,
        )
        messages = [{"role": "user", "content": "Hello"}]
        model.run(messages)

        # Verify that prompt_cache_key was passed to the API
        call_kwargs = mock_client.chat.completions.create.call_args[1]
        assert "prompt_cache_key" in call_kwargs
        assert call_kwargs["prompt_cache_key"] == "my-cache-key"


def test_prompt_cache_key_not_passed_when_none():
    """Test that prompt_cache_key is not passed when not set (default None)."""
    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client

        # Create mock response
        mock_response = MagicMock()
        mock_response.id = "test-id"
        mock_response.choices = [MagicMock()]
        mock_response.choices[0].message.content = "Hello"
        mock_response.choices[0].finish_reason = "stop"
        mock_response.usage = MagicMock()
        mock_response.usage.prompt_tokens = 10
        mock_response.usage.completion_tokens = 5
        mock_response.usage.total_tokens = 15

        mock_client.chat.completions.create.return_value = mock_response

        # Test with default config (no prompt_cache_key)
        model = OpenAIModel(model_type=ModelType.GPT_4O_MINI)
        messages = [{"role": "user", "content": "Hello"}]
        model.run(messages)

        # Verify that prompt_cache_key is NOT in the call kwargs
        call_kwargs = mock_client.chat.completions.create.call_args[1]
        assert "prompt_cache_key" not in call_kwargs


def test_openai_model_invalid_api_mode():
    with pytest.raises(ValueError, match="api_mode must be"):
        OpenAIModel(
            model_type=ModelType.GPT_4O_MINI,
            api_mode="invalid_mode",
        )


def test_responses_mode_non_stream_response_mapping():
    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client

        responses_payload = {
            "id": "resp_1",
            "created_at": 1741294021,
            "usage": {
                "input_tokens": 10,
                "output_tokens": 6,
                "total_tokens": 16,
            },
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "Hello from responses",
                        }
                    ],
                }
            ],
        }
        mock_client.responses.create.return_value = responses_payload

        model = OpenAIModel(
            model_type=ModelType.GPT_4O_MINI,
            api_mode="responses",
        )
        messages = [{"role": "user", "content": "Hello"}]
        response = model.run(messages)

        assert response.choices[0].message.content == "Hello from responses"
        assert response.choices[0].finish_reason == "stop"
        assert response.usage.prompt_tokens == 10
        assert response.usage.completion_tokens == 6
        assert response.usage.total_tokens == 16
        assert mock_client.responses.create.called


def test_responses_mode_stream_mapping():
    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client

        stream_events = [
            {
                "type": "response.created",
                "response": {"id": "resp_stream"},
            },
            {
                "type": "response.output_text.delta",
                "item_id": "msg_1",
                "delta": "Hi",
            },
            {
                "type": "response.output_text.delta",
                "item_id": "msg_1",
                "delta": "!",
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_stream",
                    "usage": {
                        "input_tokens": 3,
                        "output_tokens": 2,
                        "total_tokens": 5,
                    },
                },
            },
        ]

        mock_client.responses.create.return_value = stream_events

        model = OpenAIModel(
            model_type=ModelType.GPT_4O_MINI,
            model_config_dict={"stream": True},
            api_mode="responses",
        )
        messages = [{"role": "user", "content": "Hello"}]
        chunks = list(model.run(messages))

        assert len(chunks) >= 3
        assert chunks[0].choices[0].delta.content == "Hi"
        assert chunks[1].choices[0].delta.content == "!"
        assert chunks[-1].choices[0].finish_reason == "stop"
        assert chunks[-1].usage.total_tokens == 5


@pytest.fixture
def responses_stream():
    agent = ChatAgent(
        model=OpenAIModel(
            ModelType.GPT_4O_MINI,
            api_key="test",
            url="https://openai.invalid/v1",
            model_config_dict={"stream": True},
            token_counter=StubTokenCounter(),
            api_mode="responses",
        ),
        stream_accumulate=False,
    )
    body = httpx.ByteStream(
        b'event: response.output_text.delta\n'
        b'data: {"type":"response.output_text.delta","delta":"Hi",'
        b'"item_id":"msg_1","output_index":0,"content_index":0,'
        b'"sequence_number":1,"logprobs":[]}\n\n'
    )
    response = httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=body
    )
    return agent, response


def test_responses_stream_close_releases_http_response(responses_stream):
    agent, http_response = responses_stream
    with patch(
        "httpx.HTTPTransport.handle_request", return_value=http_response
    ):
        response = agent.step("Hello")
        chunks = iter(response)
        assert next(chunks).msg.content == "Hi"
        assert not http_response.is_closed
        response.close()
        assert http_response.is_closed


@pytest.mark.asyncio
async def test_responses_stream_aclose_releases_http_response(
    responses_stream,
):
    agent, http_response = responses_stream
    with patch(
        "httpx.AsyncHTTPTransport.handle_async_request",
        return_value=http_response,
    ):
        response = await agent.astep("Hello")
        chunks = aiter(response)
        assert (await anext(chunks)).msg.content == "Hi"
        assert not http_response.is_closed
        await response.aclose()
        assert http_response.is_closed


def test_responses_stream_tool_call_arguments_not_duplicated():
    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client

        stream_events = [
            {
                "type": "response.created",
                "response": {"id": "resp_stream"},
            },
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "get_weather",
                    "arguments": '{"city":"Beijing"}',
                },
            },
            {
                "type": "response.function_call_arguments.delta",
                "output_index": 0,
                "item_id": "fc_1",
                "delta": '{"city":"Beijing"}',
            },
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "get_weather",
                    "arguments": '{"city":"Beijing"}',
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_stream",
                    "usage": {
                        "input_tokens": 3,
                        "output_tokens": 2,
                        "total_tokens": 5,
                    },
                },
            },
        ]
        mock_client.responses.create.return_value = stream_events

        model = OpenAIModel(
            model_type=ModelType.GPT_4O_MINI,
            model_config_dict={"stream": True},
            api_mode="responses",
        )
        chunks = list(model.run([{"role": "user", "content": "weather?"}]))

        arg_fragments = []
        for chunk in chunks:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if not delta or not getattr(delta, "tool_calls", None):
                continue
            for tc in delta.tool_calls:
                if tc.function and tc.function.arguments:
                    arg_fragments.append(tc.function.arguments)

        assert "".join(arg_fragments) == '{"city":"Beijing"}'
        assert chunks[-1].choices[0].finish_reason == "tool_calls"


def test_responses_mode_uses_previous_response_id_and_delta_input():
    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client

        first_response = {
            "id": "resp_first",
            "created_at": 1741294021,
            "usage": {
                "input_tokens": 10,
                "output_tokens": 6,
                "total_tokens": 16,
            },
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "First turn"}],
                }
            ],
        }
        second_response = {
            "id": "resp_second",
            "created_at": 1741294022,
            "usage": {
                "input_tokens": 11,
                "output_tokens": 5,
                "total_tokens": 16,
            },
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": "Second turn"}
                    ],
                }
            ],
        }
        mock_client.responses.create.side_effect = [
            first_response,
            second_response,
        ]

        model = OpenAIModel(
            model_type=ModelType.GPT_4O_MINI,
            api_mode="responses",
        )

        # First call sends full context
        model.run(
            [
                {"role": "system", "content": "You are helpful."},
                {"role": "user", "content": "Hello"},
            ]
        )
        first_call_kwargs = mock_client.responses.create.call_args_list[
            0
        ].kwargs
        assert "previous_response_id" not in first_call_kwargs
        assert len(first_call_kwargs["input"]) == 2

        # Second call sends delta context + previous_response_id
        model.run(
            [
                {"role": "system", "content": "You are helpful."},
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "First turn"},
                {"role": "user", "content": "Continue"},
            ]
        )
        second_call_kwargs = mock_client.responses.create.call_args_list[
            1
        ].kwargs
        assert second_call_kwargs["previous_response_id"] == "resp_first"
        assert len(second_call_kwargs["input"]) == 2
        assert second_call_kwargs["input"][-1]["content"] == "Continue"


def test_responses_mode_uses_agent_session_scope_when_langfuse_is_disabled(
    monkeypatch,
):
    monkeypatch.setattr("camel.utils.langfuse._langfuse_configured", False)

    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client

        mock_client.responses.create.return_value = {
            "id": "resp_any",
            "created_at": 1741294021,
            "usage": {
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
            },
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}],
                }
            ],
        }

        model = OpenAIModel(
            model_type=ModelType.GPT_4O_MINI,
            api_mode="responses",
            api_key="dummy",
        )

        from camel.utils.langfuse import set_current_agent_session_id

        set_current_agent_session_id("agent-a")
        model._save_response_chain_state(
            model._get_response_chain_session_key(), "resp_a", 2
        )

        set_current_agent_session_id("agent-b")
        chain_state = model._prepare_responses_input_and_chain(
            [
                {"role": "system", "content": "system-b"},
                {"role": "user", "content": "hello-b"},
                {"role": "assistant", "content": "reply-b"},
            ],
            chain_enabled=True,
        )

        assert chain_state["session_key"] == "agent-b"
        assert chain_state["previous_response_id"] is None


def test_responses_mode_normalizes_function_tools_schema():
    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client

        mock_client.responses.create.return_value = {
            "id": "resp_1",
            "created_at": 1741294021,
            "usage": {
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
            },
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}],
                }
            ],
        }

        chat_style_tool = {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Get weather by city",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            },
        }

        model = OpenAIModel(
            model_type=ModelType.GPT_4O_MINI,
            api_mode="responses",
            model_config_dict={"tools": [chat_style_tool]},
        )
        model.run([{"role": "user", "content": "weather?"}])

        call_kwargs = mock_client.responses.create.call_args.kwargs
        assert "tools" in call_kwargs
        assert call_kwargs["tools"][0]["type"] == "function"
        assert call_kwargs["tools"][0]["name"] == "get_weather"
        assert "function" not in call_kwargs["tools"][0]


def test_responses_mode_structured_output_enforces_additional_properties():
    class Destination(BaseModel):
        city: str

    class TravelAdvice(BaseModel):
        destination: Destination
        clothing: str

    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client

        mock_client.responses.create.return_value = {
            "id": "resp_1",
            "created_at": 1741294021,
            "usage": {
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
            },
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": '{"destination":{"city":"NYC"},'
                            '"clothing":"coat"}',
                        }
                    ],
                }
            ],
        }

        model = OpenAIModel(
            model_type=ModelType.GPT_4O_MINI,
            api_mode="responses",
        )
        model.run(
            [{"role": "user", "content": "travel advice"}],
            response_format=TravelAdvice,
        )

        schema = mock_client.responses.create.call_args.kwargs["text"][
            "format"
        ]["schema"]
        assert schema["additionalProperties"] is False
        assert schema["$defs"]["Destination"]["additionalProperties"] is False


def test_responses_mode_converts_tool_call_history_to_input_items():
    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client

        mock_client.responses.create.return_value = {
            "id": "resp_1",
            "created_at": 1741294021,
            "usage": {
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
            },
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}],
                }
            ],
        }

        model = OpenAIModel(
            model_type=ModelType.GPT_4O_MINI,
            api_mode="responses",
        )
        model.run(
            [
                {"role": "user", "content": "How is weather?"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"Beijing"}',
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_1",
                    "content": "sunny, 28C",
                },
            ]
        )

        input_items = mock_client.responses.create.call_args.kwargs["input"]
        assert input_items[1]["type"] == "function_call"
        assert input_items[1]["call_id"] == "call_1"
        assert input_items[1]["name"] == "get_weather"
        assert input_items[2]["type"] == "function_call_output"
        assert input_items[2]["call_id"] == "call_1"
        assert "tool_calls" not in input_items[1]


def _mock_chat_completion_response(mock_client):
    mock_response = MagicMock()
    mock_response.id = "test-id"
    mock_response.choices = [MagicMock()]
    mock_response.choices[0].message.content = "Hello"
    mock_response.choices[0].finish_reason = "stop"
    mock_response.usage = MagicMock()
    mock_response.usage.prompt_tokens = 10
    mock_response.usage.completion_tokens = 5
    mock_response.usage.total_tokens = 15
    mock_client.chat.completions.create.return_value = mock_response


def _function_tool():
    return {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get weather by city",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }


def test_gpt_6_luna_defaults_reasoning_effort_none_with_tools():
    r"""camel-ai/camel#4542: GPT-6 Luna supports function calling on Chat
    Completions only with reasoning_effort set to "none", so a tool-using
    request on the default model must send it by default."""
    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client
        _mock_chat_completion_response(mock_client)

        model = OpenAIModel(model_type=ModelType.GPT_6_LUNA)
        model.run(
            [{"role": "user", "content": "Hello"}],
            tools=[_function_tool()],
        )

        call_kwargs = mock_client.chat.completions.create.call_args[1]
        assert call_kwargs["reasoning_effort"] == "none"


def test_gpt_6_luna_no_reasoning_effort_without_tools():
    r"""Without tools there is nothing to force: no reasoning_effort is
    sent, so the model's default (medium) effort applies."""
    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client
        _mock_chat_completion_response(mock_client)

        model = OpenAIModel(model_type=ModelType.GPT_6_LUNA)
        model.run([{"role": "user", "content": "Hello"}])

        call_kwargs = mock_client.chat.completions.create.call_args[1]
        assert "reasoning_effort" not in call_kwargs


def test_gpt_6_luna_keeps_explicit_reasoning_effort():
    r"""An explicitly configured reasoning_effort is never overridden."""
    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client
        _mock_chat_completion_response(mock_client)

        config = ChatGPTConfig(reasoning_effort="low").as_dict()
        model = OpenAIModel(
            model_type=ModelType.GPT_6_LUNA,
            model_config_dict=config,
        )
        model.run(
            [{"role": "user", "content": "Hello"}],
            tools=[_function_tool()],
        )

        call_kwargs = mock_client.chat.completions.create.call_args[1]
        assert call_kwargs["reasoning_effort"] == "low"


def test_gpt_6_luna_responses_mode_no_reasoning_effort_default():
    r"""The Responses API supports function calling at any reasoning
    effort, so the "none" default must not leak into that path."""
    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client
        mock_client.responses.create.return_value = {
            "id": "resp_1",
            "created_at": 1741294021,
            "usage": {
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
            },
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}],
                }
            ],
        }

        model = OpenAIModel(
            model_type=ModelType.GPT_6_LUNA,
            api_mode="responses",
            model_config_dict={"tools": [_function_tool()]},
        )
        model.run([{"role": "user", "content": "weather?"}])

        call_kwargs = mock_client.responses.create.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs


def test_gpt_6_luna_config_tools_and_none_reasoning_effort():
    r"""Passing tools and reasoning_effort=None via model_config_dict still
    defaults reasoning_effort to 'none' on Chat Completions."""
    with patch("camel.models.openai_model.OpenAI") as mock_openai:
        mock_client = MagicMock()
        mock_openai.return_value = mock_client
        _mock_chat_completion_response(mock_client)

        model = OpenAIModel(
            model_type=ModelType.GPT_6_LUNA,
            model_config_dict={
                "tools": [_function_tool()],
                "reasoning_effort": None,
            },
        )
        model.run([{"role": "user", "content": "Hello"}])

        call_kwargs = mock_client.chat.completions.create.call_args.kwargs
        assert call_kwargs["reasoning_effort"] == "none"


def test_gpt_6_luna_parse_paths_default_reasoning_effort_none_with_tools():
    r"""All Chat Completions structured-output parse/stream paths default
    reasoning_effort to 'none' when tools are provided."""
    import asyncio
    from unittest.mock import AsyncMock

    class SampleSchema(BaseModel):
        city: str

    with (
        patch("camel.models.openai_model.OpenAI") as mock_openai,
        patch("camel.models.openai_model.AsyncOpenAI") as mock_async_openai,
    ):
        mock_client = MagicMock()
        mock_async_client = MagicMock()
        mock_openai.return_value = mock_client
        mock_async_openai.return_value = mock_async_client

        mock_parsed_resp = MagicMock()
        mock_parsed_resp.id = "parse-1"
        mock_parsed_resp.choices = [MagicMock()]
        mock_parsed_resp.choices[0].message.content = '{"city": "NYC"}'
        mock_parsed_resp.choices[0].finish_reason = "stop"
        mock_parsed_resp.usage = MagicMock(
            prompt_tokens=1, completion_tokens=1, total_tokens=2
        )

        mock_client.beta.chat.completions.parse.return_value = mock_parsed_resp
        mock_async_client.beta.chat.completions.parse = AsyncMock(
            return_value=mock_parsed_resp
        )

        sync_stream_cm = MagicMock()
        sync_stream_cm.__enter__.return_value = iter([])
        mock_client.beta.chat.completions.stream.return_value = sync_stream_cm

        async def _empty_async_iter():
            if False:
                yield None

        async_stream_cm = MagicMock()
        async_stream_cm.__aenter__ = AsyncMock(
            return_value=_empty_async_iter()
        )
        async_stream_cm.__aexit__ = AsyncMock(return_value=False)
        mock_async_client.beta.chat.completions.stream.return_value = (
            async_stream_cm
        )

        # Sync & async parse
        model = OpenAIModel(model_type=ModelType.GPT_6_LUNA)
        model.run(
            [{"role": "user", "content": "Hello"}],
            response_format=SampleSchema,
            tools=[_function_tool()],
        )
        assert (
            mock_client.beta.chat.completions.parse.call_args.kwargs[
                "reasoning_effort"
            ]
            == "none"
        )

        asyncio.run(
            model.arun(
                [{"role": "user", "content": "Hello"}],
                response_format=SampleSchema,
                tools=[_function_tool()],
            )
        )
        assert (
            mock_async_client.beta.chat.completions.parse.call_args.kwargs[
                "reasoning_effort"
            ]
            == "none"
        )

        # Sync & async stream parse
        stream_model = OpenAIModel(
            model_type=ModelType.GPT_6_LUNA,
            model_config_dict={"stream": True},
        )
        stream_model.run(
            [{"role": "user", "content": "Hello"}],
            response_format=SampleSchema,
            tools=[_function_tool()],
        )
        assert (
            mock_client.beta.chat.completions.stream.call_args.kwargs[
                "reasoning_effort"
            ]
            == "none"
        )

        asyncio.run(
            stream_model.arun(
                [{"role": "user", "content": "Hello"}],
                response_format=SampleSchema,
                tools=[_function_tool()],
            )
        )
        assert (
            mock_async_client.beta.chat.completions.stream.call_args.kwargs[
                "reasoning_effort"
            ]
            == "none"
        )


def test_gpt_6_luna_token_counter_uses_o200k_base():
    r"""OpenAITokenCounter supports GPT-6 Luna and uses o200k_base."""
    counter = OpenAITokenCounter(ModelType.GPT_6_LUNA)
    assert counter.encoding.name == "o200k_base"
    assert (
        counter.count_tokens_from_messages(
            [{"role": "user", "content": "Hello"}]
        )
        > 0
    )
