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

from camel.configs import AinestraConfig
from camel.models.openai_compatible_model import OpenAICompatibleModel
from camel.types import ModelType
from camel.utils import (
    BaseTokenCounter,
    api_keys_required,
)


class AinestraModel(OpenAICompatibleModel):
    r"""LLM API served by Ainestra Cloud in a unified OpenAICompatibleModel
    interface.

    Ainestra Cloud (https://ainestracloud.com) is a multi-protocol AI gateway
    exposing OpenAI-compatible Chat Completions at
    ``https://api.ainestracloud.com/v1``.

    Use one of the predefined ``ModelType.AINESTRA_*`` enums (for multi-group
    aggregate API keys using ``<route_slug>/<model>`` routing) or pass any
    model ID enabled on your key (such as ``"deepseek-v4.1-flash"`` or
    ``"gpt-6.3-astra"`` for single-group keys) as a free-form string.
    See https://ainestracloud.com/models/ for the full public catalog.

    Args:
        model_type (Union[ModelType, str]): Model for which a backend is
            created.
        model_config_dict (Optional[Dict[str, Any]], optional): A dictionary
            that will be fed into :obj:`openai.ChatCompletion.create()`.
            If :obj:`None`, :obj:`AinestraConfig().as_dict()` will be used.
            (default: :obj:`None`)
        api_key (Optional[str], optional): The API key for authenticating
            with Ainestra Cloud. (default: :obj:`None`)
        url (Optional[str], optional): The base URL for Ainestra Cloud.
            Defaults to ``AINESTRA_API_BASE_URL`` or
            ``"https://api.ainestracloud.com/v1"``. (default: :obj:`None`)
        token_counter (Optional[BaseTokenCounter], optional): Token counter to
            use for the model. If not provided, :obj:`OpenAITokenCounter(
            ModelType.GPT_4O_MINI)` will be used. (default: :obj:`None`)
        timeout (Optional[float], optional): The timeout value in seconds for
            API calls. If not provided, falls back to ``MODEL_TIMEOUT`` or
            defaults to 180 seconds. (default: :obj:`None`)
        max_retries (int, optional): Maximum number of retries for API calls.
            (default: :obj:`3`)
        **kwargs (Any): Additional arguments to pass to the client
            initialization.
    """

    @api_keys_required([("api_key", "AINESTRA_API_KEY")])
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
            model_config_dict = AinestraConfig().as_dict()
        api_key = api_key or os.environ.get("AINESTRA_API_KEY")
        url = url or os.environ.get(
            "AINESTRA_API_BASE_URL", "https://api.ainestracloud.com/v1"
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
