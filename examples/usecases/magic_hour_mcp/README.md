<!--
Copyright 2023-2026 @ CAMEL-AI.org. All Rights Reserved.
Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
-->

# CAMEL-AI with Magic Hour Hosted MCP

This example connects a CAMEL `ChatAgent` to [Magic Hour](https://magichour.ai)'s hosted Streamable HTTP [MCP server](https://magichour.ai/mcp) (`https://mcp.magichour.ai/`) via `MCPToolkit` for AI video, image, and audio generation—including image-to-video, text-to-video, face swap, lip sync, talking photo, voice generation, and sound effects.

## Features

- **Zero Local Server Setup:** Connects directly to `https://mcp.magichour.ai/?profile=core` over Streamable HTTP with Bearer authentication (omit `?profile=core` to expose the full Magic Hour tool catalog).
- **Safe Media Generation Prompting:** Instructs the agent to avoid duplicate billable calls, let each tool apply its default resolution when unspecified, poll with `wait_for_*_project`, and preserve signed download URLs.

## Prerequisites

- Python 3.10+
- `camel-ai` installed with MCP support (`pip install "camel-ai[mcp]" python-dotenv`)
- An `OPENAI_API_KEY`
- A [Magic Hour](https://magichour.ai) account and API key ([magichour.ai/developer?tab=api-keys](https://magichour.ai/developer?tab=api-keys))

## Quickstart

1. Copy `env.example` to `.env` and add your keys:

   ```bash
   cp examples/usecases/magic_hour_mcp/env.example .env
   ```

2. Run the example:

   ```bash
   python examples/usecases/magic_hour_mcp/magic_hour_mcp_agent.py
   ```

   Or pass a custom prompt:

   ```bash
   python examples/usecases/magic_hour_mcp/magic_hour_mcp_agent.py \
     "Animate this product photo into a 5-second video with a slow camera push-in: <public image URL>"
   ```

## Resources

- [Magic Hour](https://magichour.ai)
- [Magic Hour MCP Overview](https://magichour.ai/mcp)
- [Magic Hour MCP Integration Docs](https://docs.magichour.ai/integration/model-context-protocol)
- [Magic Hour API Keys](https://magichour.ai/developer?tab=api-keys)
