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


class AinestraConfig(BaseConfig):
    r"""Defines the parameters for generating chat completions using OpenAI
    compatibility via Ainestra Cloud.

    Reference: https://docs.ainestracloud.com/

    Args:
        temperature (float, optional): Sampling temperature to use, between
            :obj:`0` and :obj:`2`. Higher values make the output more random,
            while lower values make it more focused and deterministic.
            (default: :obj:`None`)
        top_p (float, optional): An alternative to sampling with temperature,
            called nucleus sampling, where the model considers the results of
            the tokens with top_p probability mass. (default: :obj:`None`)
        n (int, optional): How many chat completion choices to generate for
            each input message. (default: :obj:`None`)
        response_format (object, optional): An object specifying the format
            that the model must output. (default: :obj:`None`)
        stream (bool, optional): If True, partial message deltas will be sent
            as server-sent events as they become available.
            (default: :obj:`None`)
        stop (str or list, optional): Up to :obj:`4` sequences where the API
            will stop generating further tokens. (default: :obj:`None`)
        max_tokens (int, optional): The maximum number of tokens to generate
            in the chat completion. (default: :obj:`None`)
        presence_penalty (float, optional): Number between :obj:`-2.0` and
            :obj:`2.0`. Positive values penalize new tokens based on whether
            they appear in the text so far. (default: :obj:`None`)
        frequency_penalty (float, optional): Number between :obj:`-2.0` and
            :obj:`2.0`. Positive values penalize new tokens based on their
            existing frequency in the text so far. (default: :obj:`None`)
        user (str, optional): A unique identifier representing your end-user.
            (default: :obj:`None`)
        tool_choice (Union[dict[str, str], str], optional): Controls which (if
            any) tool is called by the model. (default: :obj:`None`)
        extra_body (Dict[str, Any], optional): Extra request body fields to
            pass through to Ainestra Cloud. (default: :obj:`None`)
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
    extra_body: dict[str, Any] | None = None


AINESTRA_API_PARAMS = {param for param in AinestraConfig.model_fields}
