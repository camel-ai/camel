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
from unittest.mock import MagicMock, patch

from camel.toolkits.oursmeme_toolkit import OursMemeToolkit

MOCK_ACCOUNT = "0x1111111111111111111111111111111111111111"
MOCK_MARKET = "0xd1b0c9a30d23c7abfb1e88dfa5a9cf31e12a6ba2"


def test_get_tools_count() -> None:
    toolkit = OursMemeToolkit()
    tools = toolkit.get_tools()
    assert len(tools) == 6


def test_list_perpetual_markets_oi_fee_hint() -> None:
    toolkit = OursMemeToolkit(api_base_url="https://devapi.ours.meme")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "code": 0,
        "data": {
            "total": 2,
            "markets": [
                {"sym": "BTC1", "under": "BTC", "longPct": 28.0},
                {"sym": "XAU1", "under": "XAU", "longPct": 72.0},
            ],
        },
    }

    with patch("requests.post", return_value=mock_resp):
        res = toolkit.list_perpetual_markets(under="BTC")

    assert res["total"] == 2
    assert res["markets"][0]["oi_fee_hint"]["minority_open_side"] == "long"
    assert res["markets"][0]["oi_fee_hint"]["minority_open_fee_bps"] == 2.0
    assert res["markets"][1]["oi_fee_hint"]["minority_open_side"] == "short"


def test_build_open_position_tx() -> None:
    toolkit = OursMemeToolkit(
        api_base_url="https://devapi.ours.meme",
        default_account=MOCK_ACCOUNT,
    )
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "code": 0,
        "data": {
            "summary": "Market long BTC",
            "steps": [
                {
                    "step": 1,
                    "chainId": 97,
                    "to": MOCK_MARKET,
                    "data": "0xac9650d8",
                    "value": "2190000000000000",
                }
            ],
        },
    }

    with patch("requests.post", return_value=mock_resp) as mock_post:
        res = toolkit.build_open_position_tx(
            market=MOCK_MARKET,
            side="long",
            collateral_usdc=50.0,
            leverage=5.0,
        )

    assert len(res["steps"]) == 1
    assert mock_post.call_args.kwargs["json"]["account"] == MOCK_ACCOUNT


def test_input_validation_errors() -> None:
    toolkit = OursMemeToolkit()
    assert "error" in toolkit.get_account_portfolio()
    assert "error" in toolkit.build_open_position_tx(
        market="BTC", side="long", collateral_usdc=50.0, leverage=5.0
    )

    with_acct = OursMemeToolkit(default_account=MOCK_ACCOUNT)
    assert "error" in with_acct.build_open_position_tx(
        market="BTC", side="invalid", collateral_usdc=50.0, leverage=5.0
    )
    assert "error" in with_acct.build_deposit_lp_tx(market=MOCK_MARKET)
