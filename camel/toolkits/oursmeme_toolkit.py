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
from typing import Any, Dict, List, Optional

import requests

from camel.toolkits.base import BaseToolkit
from camel.toolkits.function_tool import FunctionTool
from camel.utils import MCPServer

DEFAULT_OURSMEME_API_URL = "https://devapi.ours.meme"


def _compute_oi_fee_hint(long_pct: float) -> Dict[str, Any]:
    r"""Compute which side receives the 0.02% (2 bps) OI-balancing fee."""
    if long_pct < 50.0:
        return {
            "minority_open_side": "long",
            "minority_open_fee_bps": 2.0,
            "standard_fee_bps": 3.5,
        }
    if long_pct > 50.0:
        return {
            "minority_open_side": "short",
            "minority_open_fee_bps": 2.0,
            "standard_fee_bps": 3.5,
        }
    return {
        "minority_open_side": None,
        "minority_open_fee_bps": 3.5,
        "standard_fee_bps": 3.5,
    }


@MCPServer()
class OursMemeToolkit(BaseToolkit):
    r"""A toolkit for querying Pyth-powered perpetual markets and building
    non-custodial unsigned EVM transactions on OursMeme (BNB Smart Chain).

    Supports 11 Pyth Network real-time oracle feeds (``BTC``, ``ETH``,
    ``XAU``, ``XAG``, ``BNB``, ``SOL``, ``XRP``, ``DOGE``, ``HYPE``, ``TRX``,
    ``PYTH``), ``0.02%`` (``2 bps``) OI-balancing fees / ``0.035%`` standard
    fees (``0%`` profit haircut), zero-lockup ``GM`` / ``MLV`` liquidity pools,
    and ``SubaccountRouter`` bounded session-key delegation without exposing
    raw private keys.

    Args:
        api_base_url (Optional[str]): Base URL for the OursMeme OpenAPI 3.1
            endpoint. Defaults to ``OURSMEME_API_URL`` or the BNB Chain
            Testnet sandbox. (default: :obj:`None`)
        default_account (Optional[str]): Default EVM wallet address used when
            inspecting portfolios or building unsigned calldata.
            (default: :obj:`None`)
        delegated_agent (Optional[str]): Optional ``SubaccountRouter`` hot
            session address authorized on-chain. (default: :obj:`None`)
        timeout (Optional[float]): Request timeout in seconds.
            (default: :obj:`20.0`)
    """

    def __init__(
        self,
        api_base_url: Optional[str] = None,
        default_account: Optional[str] = None,
        delegated_agent: Optional[str] = None,
        timeout: Optional[float] = 20.0,
    ) -> None:
        super().__init__(timeout=timeout)
        resolved_url = (
            api_base_url
            or os.environ.get("OURSMEME_API_URL")
            or DEFAULT_OURSMEME_API_URL
        )
        self.api_base_url = resolved_url.rstrip("/")
        self.default_account = default_account or os.environ.get(
            "OURSMEME_ACCOUNT_ADDRESS"
        )
        self.delegated_agent = delegated_agent or os.environ.get(
            "OURSMEME_AGENT_ADDRESS"
        )

    def _call_endpoint(
        self, tool_name: str, payload: Dict[str, Any]
    ) -> Dict[str, Any]:
        clean_payload = {k: v for k, v in payload.items() if v is not None}
        url = f"{self.api_base_url}/api/agent/tools/{tool_name}"
        response = requests.post(
            url, json=clean_payload, timeout=self.timeout or 20.0
        )
        if response.status_code != 200:
            return {
                "error": (
                    f"OursMeme API HTTP {response.status_code} "
                    f"on {tool_name}: {response.text}"
                )
            }
        body = response.json()
        if not isinstance(body, dict) or body.get("code") != 0:
            msg = (
                body.get("msg")
                if isinstance(body, dict)
                else "Unexpected response format"
            )
            return {"error": f"OursMeme {tool_name} error: {msg}"}
        return {"data": body.get("data")}

    def list_perpetual_markets(
        self,
        under: Optional[str] = None,
        coin_margined: bool = False,
        limit: int = 20,
    ) -> Dict[str, Any]:
        r"""List Pyth-powered perpetual markets on OursMeme (BNB Chain) with
        open-interest skew ``0.02%`` (``2 bps``) fee hints and funding rates.

        Args:
            under (Optional[str]): Optional underlying Pyth asset symbol such
                as ``BTC``, ``ETH``, ``XAU``, ``XAG``, ``BNB``, ``SOL``,
                ``XRP``, ``DOGE``, ``HYPE``, ``TRX``, or ``PYTH``.
                (default: :obj:`None`)
            coin_margined (bool): Set ``True`` to query meme-token-margined
                perpetual markets instead of USDC-margined markets.
                (default: :obj:`False`)
            limit (int): Maximum number of markets to return (1 to 100).
                (default: :obj:`20`)

        Returns:
            Dict[str, Any]: Dictionary containing total count and market list
                enriched with ``oi_fee_hint``, or an ``error`` key.
        """
        bounded_limit = max(1, min(int(limit), 100))
        res = self._call_endpoint(
            "list_markets",
            {
                "under": under,
                "coinMargined": coin_margined,
                "sort": "vol24h",
                "order": "desc",
                "limit": bounded_limit,
                "officialOnly": False,
            },
        )
        if "error" in res:
            return res

        raw_data = res.get("data") or {}
        markets: List[Dict[str, Any]] = []
        for item in raw_data.get("markets", []):
            entry = dict(item)
            long_pct = entry.get("longPct")
            if isinstance(long_pct, (int, float)):
                entry["oi_fee_hint"] = _compute_oi_fee_hint(float(long_pct))
            markets.append(entry)
        return {
            "total": raw_data.get("total", len(markets)),
            "markets": markets,
        }

    def get_market_quote(self, market: str) -> Dict[str, Any]:
        r"""Fetch market parameters, contract addresses, and live on-chain
        Pyth Network bid/ask quote for a specific OursMeme market.

        Args:
            market (str): Market contract address, short slug, token address,
                or official underlying symbol (e.g., ``BTC`` or ``XAU``).

        Returns:
            Dict[str, Any]: Market details and live bid/ask quote.
        """
        market_res = self._call_endpoint("get_market", {"market": market})
        if "error" in market_res:
            return market_res
        quote_res = self._call_endpoint("get_price", {"market": market})
        if "error" in quote_res:
            return quote_res
        return {
            "market": market_res.get("data"),
            "quote": quote_res.get("data"),
        }

    def get_account_portfolio(
        self, account: Optional[str] = None
    ) -> Dict[str, Any]:
        r"""Inspect open perpetual positions, zero-lockup GM/MLV LP shares,
        and Coin-Days USDC dividends for an EVM wallet.

        Args:
            account (Optional[str]): EVM wallet address to inspect. Defaults
                to ``default_account``. (default: :obj:`None`)

        Returns:
            Dict[str, Any]: Account positions, orders, and LP share balances.
        """
        target = account or self.default_account
        if not target:
            return {"error": "An EVM `account` address is required."}
        res = self._call_endpoint("get_account", {"account": target})
        if "error" in res:
            return res
        return {"account": target, "portfolio": res.get("data")}

    def build_open_position_tx(
        self,
        market: str,
        side: str,
        collateral_usdc: float,
        leverage: float,
        account: Optional[str] = None,
        slippage_pct: float = 0.3,
        limit_price: Optional[float] = None,
        take_profit: Optional[float] = None,
        stop_loss: Optional[float] = None,
    ) -> Dict[str, Any]:
        r"""Build non-custodial unsigned EVM transaction steps to open a long
        or short perpetual position on OursMeme.

        Args:
            market (str): Market contract address, short slug, or symbol.
            side (str): Position direction, either ``'long'`` or ``'short'``.
            collateral_usdc (float): Collateral value in USD (minimum 10).
            leverage (float): Leverage multiplier within market bounds.
            account (Optional[str]): EVM wallet address signing or owning the
                position. Defaults to ``default_account``.
                (default: :obj:`None`)
            slippage_pct (float): Maximum slippage percentage.
                (default: :obj:`0.3`)
            limit_price (Optional[float]): Optional limit trigger price.
                (default: :obj:`None`)
            take_profit (Optional[float]): Optional take-profit trigger price.
                (default: :obj:`None`)
            stop_loss (Optional[float]): Optional stop-loss trigger price.
                (default: :obj:`None`)

        Returns:
            Dict[str, Any]: Deterministic unsigned EVM transaction steps
                (``to``, ``data``, ``value``, ``chainId``,
                ``maxGasPriceWei``).
        """
        target = account or self.default_account
        if not target:
            return {"error": "An EVM `account` address is required."}
        norm_side = side.strip().lower()
        if norm_side not in {"long", "short"}:
            return {"error": "`side` must be either 'long' or 'short'."}

        res = self._call_endpoint(
            "build_open_position",
            {
                "account": target,
                "market": market,
                "side": norm_side,
                "collateralUsdc": float(collateral_usdc),
                "leverage": float(leverage),
                "slippagePct": float(slippage_pct),
                "limitPrice": limit_price,
                "takeProfit": take_profit,
                "stopLoss": stop_loss,
                "agent": self.delegated_agent,
            },
        )
        return res if "error" in res else (res.get("data") or {})

    def build_close_position_tx(
        self,
        market: str,
        side: str,
        account: Optional[str] = None,
        size_usd: Optional[float] = None,
        slippage_pct: float = 0.3,
    ) -> Dict[str, Any]:
        r"""Build non-custodial unsigned EVM transaction steps to close a full
        or partial perpetual position on OursMeme.

        Args:
            market (str): Market contract address, short slug, or symbol.
            side (str): Existing position side (``'long'`` or ``'short'``).
            account (Optional[str]): EVM wallet address. Defaults to
                ``default_account``. (default: :obj:`None`)
            size_usd (Optional[float]): Optional USD notional size for partial
                close; omit to close 100%. (default: :obj:`None`)
            slippage_pct (float): Maximum slippage percentage.
                (default: :obj:`0.3`)

        Returns:
            Dict[str, Any]: Unsigned EVM transaction steps.
        """
        target = account or self.default_account
        if not target:
            return {"error": "An EVM `account` address is required."}
        norm_side = side.strip().lower()
        if norm_side not in {"long", "short"}:
            return {"error": "`side` must be either 'long' or 'short'."}

        res = self._call_endpoint(
            "build_close_position",
            {
                "account": target,
                "market": market,
                "side": norm_side,
                "sizeUsd": size_usd,
                "slippagePct": float(slippage_pct),
                "agent": self.delegated_agent,
            },
        )
        return res if "error" in res else (res.get("data") or {})

    def build_deposit_lp_tx(
        self,
        market: str,
        account: Optional[str] = None,
        usdc: Optional[float] = None,
        tokens: Optional[float] = None,
    ) -> Dict[str, Any]:
        r"""Build non-custodial unsigned EVM transaction steps to deposit
        liquidity into a zero-lockup GM or shared MLV pool on OursMeme.

        Args:
            market (str): Market contract address, short slug, or symbol.
            account (Optional[str]): EVM wallet address. Defaults to
                ``default_account``. (default: :obj:`None`)
            usdc (Optional[float]): USDC amount for USDC-margined pools.
                (default: :obj:`None`)
            tokens (Optional[float]): Token amount for token-margined pools.
                (default: :obj:`None`)

        Returns:
            Dict[str, Any]: Unsigned EVM transaction steps.
        """
        target = account or self.default_account
        if not target:
            return {"error": "An EVM `account` address is required."}
        if usdc is None and tokens is None:
            return {
                "error": "Provide either `usdc` or `tokens` for LP deposit."
            }

        res = self._call_endpoint(
            "build_deposit_lp",
            {
                "account": target,
                "market": market,
                "usdc": usdc,
                "tokens": tokens,
            },
        )
        return res if "error" in res else (res.get("data") or {})

    def get_tools(self) -> List[FunctionTool]:
        r"""Returns a list of FunctionTool objects exposed by OursMemeToolkit.

        Returns:
            List[FunctionTool]: FunctionTool instances for perpetual market
                discovery and non-custodial EVM calldata generation.
        """
        return [
            FunctionTool(self.list_perpetual_markets),
            FunctionTool(self.get_market_quote),
            FunctionTool(self.get_account_portfolio),
            FunctionTool(self.build_open_position_tx),
            FunctionTool(self.build_close_position_tx),
            FunctionTool(self.build_deposit_lp_tx),
        ]
