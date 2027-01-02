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

import json

from camel.agents import ChatAgent
from camel.models import ModelFactory
from camel.toolkits import FetchGridToolkit
from camel.types import ModelPlatformType, ModelType

# Initialize FetchGridToolkit (reads FETCHGRID_API_KEY from environment)
ig_toolkit = FetchGridToolkit()

# Example 1: Fetch public Instagram profile metadata
profile = ig_toolkit.get_instagram_profile(username="nike")
print(json.dumps(profile, indent=2))
"""
===============================================================================
{
  "ok": true,
  "data": {
    "username": "nike",
    "full_name": "Nike",
    "biography": "Just Do It.",
    "follower_count": 289405846,
    "following_count": 270,
    "media_count": 1684,
    "is_verified": true
  }
}
===============================================================================
"""

# Example 2: Use FetchGridToolkit with a CAMEL ChatAgent
model = ModelFactory.create(
    model_platform=ModelPlatformType.DEFAULT,
    model_type=ModelType.DEFAULT,
)

agent = ChatAgent(
    system_message=(
        "You are a social media analyst that inspects public Instagram "
        "creator profiles, Reels, and account transparency metadata."
    ),
    model=model,
    tools=[*ig_toolkit.get_tools()],
)

response = agent.step(
    "Check @nike on Instagram and summarize their follower count and recent "
    "Reels engagement."
)
print(response.msgs[0].content)
