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

import pytest

from camel.configs import LunomiConfig
from camel.models import LunomiModel, ModelFactory
from camel.types import ModelPlatformType, ModelType
from camel.utils import OpenAITokenCounter


@pytest.mark.parametrize(
    "model_type",
    [
        ModelType.LUNOMI_DEEPSEEK_V4_1_FLASH_UNCENSORED,
        ModelType.LUNOMI_DEEPSEEK_V4_1_FLASH_UNCENSORED_NOTHINK,
        ModelType.LUNOMI_QWEN4_35B_A3B_UNCENSORED,
        ModelType.LUNOMI_QWEN4_35B_A3B_UNCENSORED_NOTHINK,
    ],
)
def test_lunomi_model(model_type: ModelType, monkeypatch):
    monkeypatch.setenv("LUNOMI_API_KEY", "test_key")
    model_config_dict = LunomiConfig().as_dict()
    model = LunomiModel(model_type, model_config_dict)
    assert model.model_type == model_type
    assert model.model_config_dict == model_config_dict
    assert model._url == "https://api.lunomi.io/v1"
    assert isinstance(model.token_counter, OpenAITokenCounter)
    assert isinstance(model.model_type.value_for_tiktoken, str)
    assert model.model_type.token_limit == 1_048_576
    assert model.model_type.is_lunomi


def test_lunomi_model_factory(monkeypatch):
    monkeypatch.setenv("LUNOMI_API_KEY", "test_key")
    model = ModelFactory.create(
        model_platform=ModelPlatformType.LUNOMI,
        model_type=ModelType.LUNOMI_DEEPSEEK_V4_1_FLASH_UNCENSORED,
    )
    assert isinstance(model, LunomiModel)
    assert ModelPlatformType.LUNOMI.is_lunomi
    assert model._url == "https://api.lunomi.io/v1"


def test_lunomi_model_custom_url(monkeypatch):
    monkeypatch.setenv("LUNOMI_API_KEY", "test_key")
    monkeypatch.setenv(
        "LUNOMI_API_BASE_URL", "https://custom.lunomi.example/v1"
    )
    model = LunomiModel(ModelType.LUNOMI_QWEN4_35B_A3B_UNCENSORED)
    assert model._url == "https://custom.lunomi.example/v1"
