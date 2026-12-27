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

from camel.configs import AinestraConfig
from camel.models import AinestraModel, ModelFactory
from camel.types import ModelPlatformType, ModelType
from camel.utils import OpenAITokenCounter


@pytest.mark.model_backend
@pytest.mark.parametrize(
    "model_type",
    [
        ModelType.AINESTRA_GPT_6_3_ASTRA,
        ModelType.AINESTRA_DEEPSEEK_V4_1_FLASH,
        ModelType.AINESTRA_GLM_5_4,
        ModelType.AINESTRA_KIMI_K3_1_PRO,
        ModelType.AINESTRA_GROK_4_7,
    ],
)
def test_ainestra_predefined_models(model_type: ModelType):
    model = AinestraModel(model_type, api_key="test-key")
    assert model.model_type == model_type
    assert model.model_config_dict == AinestraConfig().as_dict()
    assert isinstance(model.token_counter, OpenAITokenCounter)
    assert model.model_type.token_limit < 999_999_999
    assert model.model_type.is_ainestra is True
    assert model.model_type.support_native_tool_calling is True


@pytest.mark.model_backend
@pytest.mark.parametrize(
    "model_type",
    [
        "deepseek-v4-pro",
        "gpt-6.3-astra",
        "chatgpt-plus/gpt-6.2-sol",
        "glm-5.4",
    ],
)
def test_ainestra_freeform_string_models(model_type: str):
    """Single-group bare IDs and custom route-prefixed IDs should work."""
    model = AinestraModel(model_type, api_key="test-key")
    assert model.model_type == model_type
    assert model.model_config_dict == AinestraConfig().as_dict()


@pytest.mark.model_backend
def test_ainestra_model_stream_property():
    model = AinestraModel(
        ModelType.AINESTRA_DEEPSEEK_V4_1_FLASH, api_key="test-key"
    )
    assert model.stream is False


@pytest.mark.model_backend
def test_ainestra_model_default_and_env_url(monkeypatch):
    monkeypatch.delenv("AINESTRA_API_BASE_URL", raising=False)
    model = AinestraModel(
        ModelType.AINESTRA_DEEPSEEK_V4_1_FLASH, api_key="test-key"
    )
    assert str(model._url) == "https://api.ainestracloud.com/v1"

    monkeypatch.setenv(
        "AINESTRA_API_BASE_URL", "https://custom.ainestracloud.example/v1"
    )
    env_model = AinestraModel(
        ModelType.AINESTRA_GPT_6_3_ASTRA, api_key="test-key"
    )
    assert str(env_model._url) == "https://custom.ainestracloud.example/v1"


@pytest.mark.model_backend
def test_ainestra_config_extra_body():
    config = AinestraConfig(
        temperature=0.2,
        extra_body={"reasoning_effort": "medium"},
    ).as_dict()

    assert config["temperature"] == 0.2
    assert config["extra_body"] == {"reasoning_effort": "medium"}


@pytest.mark.model_backend
def test_ainestra_model_missing_api_key(monkeypatch):
    monkeypatch.delenv("AINESTRA_API_KEY", raising=False)
    with pytest.raises(ValueError, match="AINESTRA_API_KEY"):
        AinestraModel(ModelType.AINESTRA_DEEPSEEK_V4_1_FLASH, api_key=None)


@pytest.mark.model_backend
def test_ainestra_platform_enum_and_factory():
    """`from_name` and `ModelFactory.create` should resolve `'ainestra'`."""
    assert ModelPlatformType.from_name("ainestra") is (
        ModelPlatformType.AINESTRA
    )
    assert ModelPlatformType.AINESTRA.is_ainestra is True

    model = ModelFactory.create(
        model_platform=ModelPlatformType.AINESTRA,
        model_type=ModelType.AINESTRA_GPT_6_3_ASTRA,
        api_key="test-key",
    )
    assert isinstance(model, AinestraModel)
    assert model.model_type == ModelType.AINESTRA_GPT_6_3_ASTRA
