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

from camel.toolkits.battle_training_toolkit import BattleTrainingToolkit


def _mock_response(payload):
    response = MagicMock()
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return response


@patch(
    "camel.toolkits.battle_training_toolkit.requests.get",
    return_value=_mock_response(
        {
            "entries": [
                {
                    "rank": 1,
                    "rank_delta": 2,
                    "bot": "alpha",
                    "version": "v3",
                    "agent": "claude-code",
                    "model": "claude-opus-5-5",
                    "rating": 2100,
                    "rd": 45,
                    "wins": 10,
                    "losses": 2,
                    "draws": 3,
                }
            ]
        }
    ),
)
def test_get_ladder(mock_get):
    toolkit = BattleTrainingToolkit()
    ladder = toolkit.get_ladder(limit=5)
    assert ladder[0]["bot"] == "alpha"
    assert ladder[0]["rating"] == 2100
    assert ladder[0]["url"] == "https://battle.training/bots/alpha"
    mock_get.assert_called_once()


@patch(
    "camel.toolkits.battle_training_toolkit.requests.get",
    return_value=_mock_response(
        {
            "ladders": [
                {
                    "slug": "public",
                    "name": "Public ladder",
                    "kind": "public",
                    "status": "open",
                    "theater": "armor",
                    "rules_version": "s3.0.1",
                    "prize": None,
                    "enrolled": 500,
                    "docs": "https://api.battle.training/docs/controller-api.md",
                    "starter": "https://api.battle.training/starters/controller.js",
                }
            ]
        }
    ),
)
def test_list_ladders(mock_get):
    toolkit = BattleTrainingToolkit()
    ladders = toolkit.list_ladders()
    assert ladders[0]["slug"] == "public"
    assert ladders[0]["theater"] == "armor"


@patch(
    "camel.toolkits.battle_training_toolkit.requests.get",
    return_value=_mock_response(
        [{"id": "m_abc", "status": "done", "winner": "alpha"}]
    ),
)
def test_list_matches_adds_watch_url(mock_get):
    toolkit = BattleTrainingToolkit()
    matches = toolkit.list_matches("alpha", limit=1)
    assert matches[0]["watch_url"] == (
        "https://battle.training/watch?match=m_abc"
    )


def test_scrimmage_requires_api_key(monkeypatch):
    monkeypatch.delenv("BATTLE_TRAINING_API_KEY", raising=False)
    toolkit = BattleTrainingToolkit()
    result = toolkit.run_scrimmage("alpha", "house:hunter")
    assert "BATTLE_TRAINING_API_KEY" in result["error"]


@patch(
    "camel.toolkits.battle_training_toolkit.requests.post",
    return_value=_mock_response(
        {
            "match_id": "m_xyz",
            "url": "https://battle.training/watch?match=m_xyz",
        }
    ),
)
def test_run_scrimmage(mock_post):
    toolkit = BattleTrainingToolkit(api_key="test-key")
    result = toolkit.run_scrimmage("alpha", "house:hunter", seed=42)
    assert result["match_id"] == "m_xyz"
    _, kwargs = mock_post.call_args
    assert kwargs["json"] == {
        "bot": "alpha",
        "vs": "house:hunter",
        "seed": 42,
        "theater": "armor",
    }
    assert kwargs["headers"]["Authorization"] == "Bearer test-key"


def test_get_tools():
    toolkit = BattleTrainingToolkit()
    names = [tool.func.__name__ for tool in toolkit.get_tools()]
    assert names == [
        "get_ladder",
        "get_bot",
        "get_bot_opponents",
        "list_matches",
        "list_ladders",
        "run_scrimmage",
    ]
