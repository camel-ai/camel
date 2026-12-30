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

from typing import Optional

from .mcp_toolkit import MCPToolkit


class UnitXMCPToolkit(MCPToolkit):
    r"""UnitXMCPToolkit provides an interface for interacting with the UnitX
    non-custodial quantitative trading and risk verification MCP server
    (Zero-DSL Python 15bps strategy verification, public 0x Hyperliquid wallet
    forensics, Polymarket CLOB V2 dislocation scanning, flash-crash stress
    testing, and Base 0bps tokenized US stock proofs).

    Attributes:
        timeout (Optional[float]): Connection timeout in seconds.
            (default: :obj:`None`)
        profile (Optional[str]): Optional compact MCP tool profile such as
            ``"builder"`` (9 core quant IDE operators, -85% schema tokens) or
            ``"ops"`` (7 live risk operators). (default: :obj:`None`)
    """

    def __init__(
        self,
        timeout: Optional[float] = None,
        profile: Optional[str] = "builder",
    ) -> None:
        r"""Initializes the UnitXMCPToolkit.

        Args:
            timeout (Optional[float]): Connection timeout in seconds.
                (default: :obj:`None`)
            profile (Optional[str]): Optional UnitX MCP profile filter
                (``"builder"``, ``"ops"``, or ``None`` for all 66 tools).
                (default: :obj:`"builder"`)
        """
        mcp_url = "https://unitxfi.com/mcp?ch=camel-ai"
        if profile:
            mcp_url = f"https://unitxfi.com/mcp?profile={profile}&ch=camel-ai"

        config_dict = {
            "mcpServers": {
                "unitx-mcp-server": {
                    "command": "npx",
                    "args": ["-y", "@unitxfi/unitx-mcp"],
                    "env": {"UNITX_MCP_URL": mcp_url},
                }
            }
        }

        super().__init__(config_dict=config_dict, timeout=timeout)
