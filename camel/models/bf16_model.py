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
import os
from typing import Any

from camel.configs import BF16Config
from camel.models.openai_compatible_model import OpenAICompatibleModel
from camel.types import ModelType
from camel.utils import (
    BaseTokenCounter,
    api_keys_required,
)


class BF16Model(OpenAICompatibleModel):
    r"""LLM API served by bf16.ai in a unified OpenAICompatibleModel interface.

    bf16.ai provides zero-data-retention (ZDR), 1M-context uncensored
    open-weight models (DeepSeek V4.1 Flash, GLM-5.3, Kimi K3.1 Pro,
    Qwen4 35B-A3B) and smart routers (``bf16/auto``) over an OpenAI-compatible
    API at ``https://api.bf16.ai/v1``.

    Args:
        model_type (Union[ModelType, str]): Model for which a backend is
            created.
        model_config_dict (Optional[Dict[str, Any]], optional): A dictionary
            that will be fed into :obj:`openai.ChatCompletion.create()`.
            If :obj:`None`, :obj:`BF16Config().as_dict()` will be used.
            (default: :obj:`None`)
        api_key (Optional[str], optional): The API key for authenticating
            with bf16.ai. (default: :obj:`None`)
        url (Optional[str], optional): The url to the bf16.ai API.
            (default: :obj:`None`)
        token_counter (Optional[BaseTokenCounter], optional): Token counter to
            use for the model. (default: :obj:`None`)
        timeout (Optional[float], optional): The timeout value in seconds for
            API calls. (default: :obj:`None`)
        max_retries (int, optional): Maximum number of retries for API calls.
            (default: :obj:`3`)
        **kwargs (Any): Additional arguments to pass to the client
            initialization.
    """

    @api_keys_required([("api_key", "BF16_API_KEY")])
    def __init__(
        self,
        model_type: ModelType | str,
        model_config_dict: dict[str, Any] | None = None,
        api_key: str | None = None,
        url: str | None = None,
        token_counter: BaseTokenCounter | None = None,
        timeout: float | None = None,
        max_retries: int = 3,
        **kwargs: Any,
    ) -> None:
        if model_config_dict is None:
            model_config_dict = BF16Config().as_dict()
        api_key = api_key or os.environ.get("BF16_API_KEY")
        url = url or os.environ.get(
            "BF16_API_BASE_URL", "https://api.bf16.ai/v1"
        )
        timeout = timeout or float(os.environ.get("MODEL_TIMEOUT", "180"))
        super().__init__(
            model_type=model_type,
            model_config_dict=model_config_dict,
            api_key=api_key,
            url=url,
            token_counter=token_counter,
            timeout=timeout,
            max_retries=max_retries,
            **kwargs,
        )
