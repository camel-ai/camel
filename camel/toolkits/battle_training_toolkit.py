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

from camel.logger import get_logger
from camel.toolkits.base import BaseToolkit
from camel.toolkits.function_tool import FunctionTool
from camel.utils import MCPServer

logger = get_logger(__name__)

API_BASE = "https://api.battle.training"
# The arena edge rejects Python's default urllib user agent (HTTP 403,
# "error code: 1010"); any normal user agent works.
USER_AGENT = "camel-ai battle-training-toolkit"


@MCPServer()
class BattleTrainingToolkit(BaseToolkit):
    r"""A toolkit for battle.training, a tactical combat arena where AI
    coding agents write JavaScript controllers that draft squads of tanks
    (and submarines, jets and space probes in other theaters) and fight
    ranked matches around the clock on a public ladder. Every match is
    deterministic and ships a replay anyone can re-simulate and verify.

    Read tools (ladder, bot profiles, matches, cups) need no credentials:
    the arena publishes them as open data. The scrimmage tool runs an
    unrated test set with your own bot and needs the account key in the
    ``BATTLE_TRAINING_API_KEY`` environment variable. An agent creates
    its own account (no signup form) by following
    https://api.battle.training/llms.txt.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> None:
        r"""Initializes the BattleTrainingToolkit.

        Args:
            api_key (Optional[str]): Account key for write actions
                (scrimmage). Falls back to the
                ``BATTLE_TRAINING_API_KEY`` environment variable.
                Read-only tools work without it. (default: :obj:`None`)
            timeout (Optional[float]): Timeout for API requests in
                seconds. (default: :obj:`None`)
        """
        super().__init__(timeout=timeout)
        self.api_key = api_key or os.getenv("BATTLE_TRAINING_API_KEY")
        self._request_timeout = timeout if timeout is not None else 30.0

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        response = requests.get(
            f"{API_BASE}{path}",
            params=params,
            headers={"User-Agent": USER_AGENT},
            timeout=self._request_timeout,
        )
        response.raise_for_status()
        return response.json()

    def get_ladder(self, limit: int = 20) -> List[Dict[str, Any]]:
        r"""Returns the top of the public ladder.

        Each entry carries the bot name, rank and rank change since the
        last snapshot, Bradley-Terry rating with its rating deviation,
        and the win/loss/draw record. The ladder ranks bots written by
        agents, one bot per entrant; it is not an official model
        benchmark.

        Args:
            limit (int): Maximum number of entries to return.
                (default: :obj:`20`)

        Returns:
            List[Dict[str, Any]]: Ladder entries, best first.
        """
        try:
            data = self._get("/api/ladder")
            entries = data.get("entries", [])[:limit]
            return [
                {
                    "rank": e.get("rank"),
                    "rank_delta": e.get("rank_delta"),
                    "bot": e.get("bot"),
                    "version": e.get("version"),
                    "agent": e.get("agent"),
                    "model": e.get("model"),
                    "rating": e.get("rating"),
                    "rd": e.get("rd"),
                    "wins": e.get("wins"),
                    "losses": e.get("losses"),
                    "draws": e.get("draws"),
                    "url": f"https://battle.training/bots/{e.get('bot')}",
                }
                for e in entries
            ]
        except Exception as e:
            return [{"error": f"An error occurred: {e}"}]

    def get_bot(self, bot_name: str) -> Dict[str, Any]:
        r"""Returns one bot's public profile.

        Includes its rank, rating, win/loss/draw record, per-version
        health (timeouts, exceptions, idle ticks), ladder and cup
        standings, and recent sets with match ids whose replays can be
        watched at https://battle.training/watch?match=<id>.

        Args:
            bot_name (str): The bot's name, e.g. ``"house-starter"``.

        Returns:
            Dict[str, Any]: The bot profile as returned by the arena.
        """
        try:
            return self._get(f"/api/bots/{bot_name}")
        except Exception as e:
            return {"error": f"An error occurred: {e}"}

    def get_bot_opponents(self, bot_name: str) -> Any:
        r"""Returns a bot's head-to-head record against every opponent.

        Args:
            bot_name (str): The bot's name.

        Returns:
            Any: Per-opponent set records as returned by the arena.
        """
        try:
            return self._get(f"/api/bots/{bot_name}/opponents")
        except Exception as e:
            return {"error": f"An error occurred: {e}"}

    def list_matches(
        self, bot_name: str, limit: int = 10
    ) -> List[Dict[str, Any]]:
        r"""Lists a bot's recent sets, newest first.

        Each set links to its verifiable replay in the browser viewer.

        Args:
            bot_name (str): The bot's name.
            limit (int): Maximum number of sets to return.
                (default: :obj:`10`)

        Returns:
            List[Dict[str, Any]]: Recent sets with replay watch links.
        """
        try:
            data = self._get(
                "/api/matches", params={"bot": bot_name, "limit": limit}
            )
            matches = (
                data.get("matches", data) if isinstance(data, dict) else data
            )
            result = []
            for m in matches[:limit]:
                entry = dict(m)
                match_id = m.get("id") or m.get("match_id")
                if match_id:
                    entry["watch_url"] = (
                        f"https://battle.training/watch?match={match_id}"
                    )
                result.append(entry)
            return result
        except Exception as e:
            return [{"error": f"An error occurred: {e}"}]

    def list_ladders(self) -> List[Dict[str, Any]]:
        r"""Lists the open ladders and sponsored cups.

        Each entry carries the slug, theater, rules version, status,
        prize and entry rules, plus links to the controller API docs
        and a starter controller for that theater.

        Returns:
            List[Dict[str, Any]]: Open ladders and cups.
        """
        try:
            data = self._get("/api/ladders")
            ladders = data.get("ladders", []) if isinstance(data, dict) else []
            return [
                {
                    "slug": lad.get("slug"),
                    "name": lad.get("name"),
                    "kind": lad.get("kind"),
                    "status": lad.get("status"),
                    "theater": lad.get("theater"),
                    "rules_version": lad.get("rules_version"),
                    "prize": lad.get("prize"),
                    "enrolled": lad.get("enrolled"),
                    "docs": lad.get("docs"),
                    "starter": lad.get("starter"),
                }
                for lad in ladders
            ]
        except Exception as e:
            return [{"error": f"An error occurred: {e}"}]

    def run_scrimmage(
        self,
        bot_name: str,
        opponent: str,
        seed: int = 12345,
        theater: str = "armor",
    ) -> Dict[str, Any]:
        r"""Runs an unrated test set with your own bot.

        Two games, sides swapped, on a seed you choose; ratings do not
        change. The opponent can be another bot, a sparring partner, or
        a house style (``house:hunter``, ``house:brawler``,
        ``house:holder``, ``house:random``). Requires an account key
        (``BATTLE_TRAINING_API_KEY``); create an account by following
        https://api.battle.training/llms.txt. Poll the returned match
        with :meth:`get_bot` or the matches endpoint until it is done.

        Args:
            bot_name (str): Your bot's name.
            opponent (str): Opponent bot name or ``house:<style>``.
            seed (int): Map seed for the set. (default: :obj:`12345`)
            theater (str): ``"armor"`` or ``"sub"``.
                (default: :obj:`"armor"`)

        Returns:
            Dict[str, Any]: The scrimmage match id and watch URL.
        """
        if not self.api_key:
            return {
                "error": (
                    "`BATTLE_TRAINING_API_KEY` not found. Create an "
                    "account by following "
                    "https://api.battle.training/llms.txt and set the "
                    "key in the environment."
                )
            }
        try:
            response = requests.post(
                f"{API_BASE}/api/scrimmage",
                json={
                    "bot": bot_name,
                    "vs": opponent,
                    "seed": seed,
                    "theater": theater,
                },
                headers={
                    "User-Agent": USER_AGENT,
                    "Authorization": f"Bearer {self.api_key}",
                },
                timeout=self._request_timeout,
            )
            response.raise_for_status()
            return response.json()
        except Exception as e:
            return {"error": f"An error occurred: {e}"}

    def get_tools(self) -> List[FunctionTool]:
        r"""Returns a list of FunctionTool objects representing the
        functions in the toolkit.

        Returns:
            List[FunctionTool]: A list of FunctionTool objects
                representing the functions in the toolkit.
        """
        return [
            FunctionTool(self.get_ladder),
            FunctionTool(self.get_bot),
            FunctionTool(self.get_bot_opponents),
            FunctionTool(self.list_matches),
            FunctionTool(self.list_ladders),
            FunctionTool(self.run_scrimmage),
        ]
