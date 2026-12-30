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

from collections.abc import Sequence
from typing import Any

from camel.configs.base_config import BaseConfig
from camel.types import NotGiven


class BF16Config(BaseConfig):
    r"""Defines the parameters for generating chat completions using OpenAI
    compatibility via bf16.ai.

    Reference: https://bf16.ai/docs

    Args:
        temperature (float, optional): Sampling temperature to use, between
            :obj:`0` and :obj:`2`. (default: :obj:`None`)
        top_p (float, optional): Nucleus sampling probability mass threshold.
            (default: :obj:`None`)
        n (int, optional): Number of chat completion choices to generate.
            (default: :obj:`None`)
        stream (bool, optional): Whether to stream partial message deltas.
            (default: :obj:`None`)
        stop (str or list, optional): Stop sequences. (default: :obj:`None`)
        max_tokens (int, optional): Maximum number of tokens to generate.
            (default: :obj:`None`)
        presence_penalty (float, optional): Number between :obj:`-2.0` and
            :obj:`2.0`. (default: :obj:`None`)
        response_format (object, optional): Structured JSON output format.
            (default: :obj:`None`)
        frequency_penalty (float, optional): Number between :obj:`-2.0` and
            :obj:`2.0`. (default: :obj:`None`)
        user (str, optional): End-user identifier. (default: :obj:`None`)
        tool_choice (Union[dict[str, str], str], optional): Controls which tool
            is called by the model. (default: :obj:`None`)
        reasoning_effort (str, optional): Reasoning effort level
            (:obj:`"none"`, :obj:`"low"`, :obj:`"medium"`, :obj:`"high"`,
            :obj:`"max"`). (default: :obj:`None`)
        extra_body (Dict[str, Any], optional): Extra request body fields to
            pass through to bf16.ai. (default: :obj:`None`)
    """

    temperature: float | None = None
    top_p: float | None = None
    n: int | None = None
    stream: bool | None = None
    stop: str | Sequence[str] | NotGiven | None = None
    max_tokens: int | NotGiven | None = None
    presence_penalty: float | None = None
    response_format: dict | NotGiven | None = None
    frequency_penalty: float | None = None
    user: str | None = None
    tool_choice: dict[str, str | dict[str, str]] | str | None = None
    reasoning_effort: str | None = None
    extra_body: dict[str, Any] | None = None


BF16_API_PARAMS = set(BF16Config.model_fields)
