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

from camel.agents import ChatAgent
from camel.configs import BF16Config
from camel.models import ModelFactory
from camel.types import ModelPlatformType, ModelType

"""
Set the BF16_API_KEY environment variable before running this example:

    export BF16_API_KEY="sk-bf16-v1-..."

bf16.ai (https://bf16.ai) serves 1M-context uncensored open-weight models
with zero prompt/response retention at https://api.bf16.ai/v1.
"""

model = ModelFactory.create(
    model_platform=ModelPlatformType.BF16,
    model_type=ModelType.BF16_DEEPSEEK_V4_1_FLASH_UNCENSORED_FAST,
    model_config_dict=BF16Config(temperature=0.2).as_dict(),
)

agent = ChatAgent(
    system_message="You are a helpful assistant.",
    model=model,
)
response = agent.step(
    "Say hi to CAMEL AI, an open-source community dedicated to the "
    "study of autonomous and communicative agents."
)
print(response.msgs[0].content)
