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

from camel.configs import BF16Config
from camel.models import BF16Model, ModelFactory
from camel.types import ModelPlatformType, ModelType
from camel.utils import OpenAITokenCounter


@pytest.mark.model_backend
@pytest.mark.parametrize(
    "model_type",
    [
        ModelType.BF16_AUTO,
        ModelType.BF16_DEEPSEEK_V4_1_FLASH_UNCENSORED,
        ModelType.BF16_DEEPSEEK_V4_1_FLASH_UNCENSORED_FAST,
        ModelType.BF16_GLM_5_3_FLASH_UNCENSORED,
        ModelType.BF16_GLM_5_3_UNCENSORED,
        ModelType.BF16_KIMI_K3_1_PRO_UNCENSORED,
        ModelType.BF16_QWEN4_35B_A3B_UNCENSORED,
    ],
)
def test_bf16_predefined_models(model_type: ModelType):
    model = BF16Model(model_type, api_key="test-key")
    assert model.model_type == model_type
    assert model.model_config_dict == BF16Config().as_dict()
    assert isinstance(model.token_counter, OpenAITokenCounter)
    assert model.model_type.token_limit == 1_048_576
    assert model.model_type.is_bf16 is True
    assert model.model_type.support_native_tool_calling is True


@pytest.mark.model_backend
@pytest.mark.parametrize(
    "model_type",
    [
        "deepseek/deepseek-v4.1-flash-uncensored-fast",
        "qwen/qwen4-35b-a3b-uncensored",
        "bf16/auto:coding",
    ],
)
def test_bf16_freeform_string_models(model_type: str):
    model = BF16Model(model_type, api_key="test-key")
    assert model.model_type == model_type
    assert model.model_config_dict == BF16Config().as_dict()


@pytest.mark.model_backend
def test_bf16_model_default_url_and_factory():
    model = ModelFactory.create(
        model_platform=ModelPlatformType.BF16,
        model_type=ModelType.BF16_DEEPSEEK_V4_1_FLASH_UNCENSORED_FAST,
        api_key="test-key",
    )
    assert isinstance(model, BF16Model)
    assert str(model._url) == "https://api.bf16.ai/v1"
    assert model.stream is False


@pytest.mark.model_backend
def test_bf16_model_missing_api_key(monkeypatch):
    monkeypatch.delenv("BF16_API_KEY", raising=False)
    with pytest.raises(ValueError, match="BF16_API_KEY"):
        BF16Model(ModelType.BF16_AUTO, api_key=None)


@pytest.mark.model_backend
def test_bf16_platform_enum():
    assert ModelPlatformType.from_name("bf16") is ModelPlatformType.BF16
    assert ModelPlatformType.BF16.is_bf16 is True
