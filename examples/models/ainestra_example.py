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
from camel.configs import AinestraConfig
from camel.models import ModelFactory
from camel.types import ModelPlatformType, ModelType

"""
Set the AINESTRA_API_KEY environment variable before running this example:

    export AINESTRA_API_KEY="your_ainestra_api_key_here"

Ainestra Cloud (https://ainestracloud.com) provides OpenAI-compatible access
across frontier models at https://api.ainestracloud.com/v1. Full catalog:
https://ainestracloud.com/models/
"""

# Example 1: Predefined enum for a multi-group aggregate API key
# (`<route_slug>/<model>` routing).
model = ModelFactory.create(
    model_platform=ModelPlatformType.AINESTRA,
    model_type=ModelType.AINESTRA_DEEPSEEK_V4_1_FLASH,
    model_config_dict=AinestraConfig(temperature=0.2).as_dict(),
)

agent = ChatAgent(
    system_message="You are a helpful assistant.",
    model=model,
)
response = agent.step("Say hi to CAMEL AI community.")
print(response.msgs[0].content)

# Example 2: Free-form model ID string (for single-group keys or any model
# listed by `GET https://api.ainestracloud.com/v1/models`).
custom_model = ModelFactory.create(
    model_platform=ModelPlatformType.AINESTRA,
    model_type="gpt-6.3-astra",
    model_config_dict=AinestraConfig(temperature=0.2).as_dict(),
)

custom_agent = ChatAgent(
    system_message="You are a helpful assistant.",
    model=custom_model,
)
print(custom_agent.step("Reply with the single word: pong.").msgs[0].content)
