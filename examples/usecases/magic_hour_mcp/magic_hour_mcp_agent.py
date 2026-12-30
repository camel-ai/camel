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
"""CAMEL ChatAgent connected to Magic Hour's hosted Streamable HTTP MCP server.

Setup:
1. Create a Magic Hour API key at https://magichour.ai/developer?tab=api-keys
2. Set MAGIC_HOUR_API_KEY and OPENAI_API_KEY in your environment (or .env)
3. Run: python examples/usecases/magic_hour_mcp/magic_hour_mcp_agent.py

Magic Hour MCP overview: https://magichour.ai/mcp
Magic Hour MCP docs: https://docs.magichour.ai/integration/model-context-protocol
"""

import asyncio
import os
import sys

from dotenv import load_dotenv

from camel.agents import ChatAgent
from camel.models import ModelFactory
from camel.toolkits import MCPToolkit
from camel.types import ModelPlatformType, ModelType

load_dotenv()

# Use ?profile=core for a compact core toolset; omit it for the full catalog.
MAGIC_HOUR_MCP_URL = os.getenv(
    "MAGIC_HOUR_MCP_URL",
    "https://mcp.magichour.ai/?profile=core",
)

SYSTEM_MESSAGE = (
    "You create and edit AI images, videos, and audio using Magic Hour MCP tools. "
    "Call each creation tool once per request because generation bills credits. "
    "Omit resolution unless the user specifies one so each tool uses its default. "
    "Retain the returned project ID, poll with the matching wait_for_*_project "
    "tool until a terminal state is reached, and return the exact signed download URL."
)


async def run_agent(prompt: str) -> None:
    magic_hour_api_key = os.getenv("MAGIC_HOUR_API_KEY")
    if not magic_hour_api_key:
        raise RuntimeError(
            "MAGIC_HOUR_API_KEY is required. Create one at "
            "https://magichour.ai/developer?tab=api-keys"
        )

    config = {
        "mcpServers": {
            "magic-hour": {
                "url": MAGIC_HOUR_MCP_URL,
                "timeout": 60,
                "headers": {
                    "Authorization": f"Bearer {magic_hour_api_key}",
                },
            }
        }
    }

    async with MCPToolkit(config_dict=config) as mcp_toolkit:
        tools = mcp_toolkit.get_tools()
        print(f"Connected to Magic Hour MCP ({len(tools)} tools loaded).")

        model = ModelFactory.create(
            model_platform=ModelPlatformType.OPENAI,
            model_type=ModelType.GPT_4O_MINI,
        )

        agent = ChatAgent(
            system_message=SYSTEM_MESSAGE,
            model=model,
            tools=tools,
        )

        response = await agent.astep(prompt)
        print(response.msgs[0].content)


if __name__ == "__main__":
    user_prompt = (
        " ".join(sys.argv[1:]).strip()
        or "Create a square studio product photo of a matte black ceramic coffee mug, "
        "wait for completion, and return the final image URL."
    )
    asyncio.run(run_agent(user_prompt))
