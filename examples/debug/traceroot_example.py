#!/usr/bin/env python3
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

r"""Trace one CAMEL step or a workshop plan. See README_traceroot.md."""

import argparse
import os

from pydantic import BaseModel

from camel.agents import ChatAgent
from camel.logger import get_logger
from camel.toolkits import MathToolkit
from camel.types import ModelPlatformType, ModelType

try:
    import traceroot  # type: ignore[import]
except ImportError as exc:
    raise ImportError(
        "Install the TraceRoot SDK as described in README_traceroot.md."
    ) from exc

MODEL = (ModelPlatformType.OPENAI, ModelType.GPT_5_4_MINI)


def add_numbers() -> str:
    r"""Trace a single agent step with a real addition tool."""
    agent = ChatAgent(
        model=MODEL, tools=[MathToolkit().math_add], max_iteration=3
    )
    response = agent.step(
        "Use math_add once to add 222991 and 1111. "
        "Return only the digits of the result."
    )
    calls = response.info["tool_calls"]
    if (
        len(calls) != 1
        or calls[0].tool_name != "math_add"
        or calls[0].result != 224102
    ):
        raise RuntimeError("Expected math_add to return 224102. Retry.")
    answer = response.msgs[0].content.strip() if response.msgs else ""
    if answer != str(calls[0].result):
        raise RuntimeError("The answer does not match the tool result.")
    return answer


# Sample prices in whole US dollars. No external booking service is used.
RATES = {
    "Loft": {"room": 180, "per_guest": 24},
    "Garden": {"room": 240, "per_guest": 16},
}


def venue_rates(venue: str) -> dict[str, int]:
    r"""Look up a venue's room and catering rates in US dollars.

    Args:
        venue (str): The venue name, either Loft or Garden.

    Returns:
        dict[str, int]: Flat room fee and catering cost per guest.
    """
    return RATES[venue]


@traceroot.observe()
def quote_venue(venue: str, guests: int) -> int:
    r"""Give each venue its own agent and check its quote against the rates."""
    traceroot.update_current_span(name=f"quote.{venue}")
    math = MathToolkit()
    agent = ChatAgent(
        model=MODEL,
        tools=[venue_rates, math.math_multiply, math.math_add],
        max_iteration=5,
    )
    response = agent.step(
        f"Quote {venue} for {guests} guests. First call venue_rates, "
        "then use math_multiply for catering and math_add to include "
        "the room fee. Return only the total in whole dollars as digits."
    )
    results = {
        call.tool_name: call.result for call in response.info["tool_calls"]
    }
    rates = RATES[venue]
    catering = guests * rates["per_guest"]
    total = rates["room"] + catering
    if (
        results.get("venue_rates") != rates
        or results.get("math_multiply") != catering
        or results.get("math_add") != total
        or not response.msgs
        or response.msgs[0].content.strip() != str(total)
    ):
        raise RuntimeError(f"Check {venue}'s tool calls and quoted total.")
    return int(results["math_add"])


class Recommendation(BaseModel):
    r"""The budget agent's decision, in whole US dollars."""

    venue: str
    total: int
    remaining: int


@traceroot.observe()
def compare_quotes(quotes: dict[str, int], budget: int) -> Recommendation:
    r"""Use both quotes to choose a venue and check the remaining budget."""
    agent = ChatAgent(
        model=MODEL, tools=[MathToolkit().math_subtract], max_iteration=3
    )
    response = agent.step(
        f"Choose the cheaper venue from these quotes in USD: {quotes}. "
        f"Call math_subtract to subtract its total from the ${budget} "
        "budget. Report the venue name, total and remaining budget.",
        response_format=Recommendation,
    )
    venue = min(quotes, key=quotes.__getitem__)
    total = quotes[venue]
    expected = Recommendation(
        venue=venue, total=total, remaining=budget - total
    )
    decision = response.msg.parsed if response.msg else None
    if decision != expected or not any(
        call.tool_name == "math_subtract" and call.result == expected.remaining
        for call in response.info["tool_calls"]
    ):
        raise RuntimeError("Check the budget agent's tool call and decision.")
    return decision


@traceroot.observe()
def plan_workshop(guests: int, budget: int) -> Recommendation:
    r"""Group independent quotes and the final decision in one trace."""
    quotes = {venue: quote_venue(venue, guests) for venue in RATES}
    return compare_quotes(quotes, budget)


def main() -> None:
    r"""Run one example and export its trace before exiting."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workshop",
        action="store_true",
        help="Compare two venue quotes with three CAMEL agents.",
    )
    args = parser.parse_args()
    if os.getenv("TRACEROOT_ENABLED", "").lower() != "true":
        raise SystemExit("Set TRACEROOT_ENABLED=true before running.")
    if os.getenv("LANGFUSE_ENABLED", "").lower() == "true":
        raise SystemExit("Disable LANGFUSE_ENABLED for this example.")
    for key in ("TRACEROOT_API_KEY", "OPENAI_API_KEY"):
        if not os.getenv(key):
            raise SystemExit(f"Set {key} before running.")

    traceroot.initialize(integrations=[traceroot.Integration.OPENAI])
    try:
        logger = get_logger(__name__)
        logger.setLevel("INFO")
        if args.workshop:
            decision = plan_workshop(guests=12, budget=450)
            logger.info("Workshop plan: %s", decision.model_dump_json())
        else:
            logger.info("Agent response: %s", add_numbers())
    finally:
        traceroot.flush()


if __name__ == "__main__":
    main()
