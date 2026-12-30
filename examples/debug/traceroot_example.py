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

r"""Trace a CAMEL agent adding two numbers. See README_traceroot.md."""

import os

from camel.agents import ChatAgent
from camel.logger import get_logger
from camel.toolkits import MathToolkit
from camel.types import ModelPlatformType, ModelType

try:
    import traceroot  # type: ignore[import]
except ImportError as exc:
    raise ImportError(
        "Install the traceroot SDK as described in README_traceroot.md."
    ) from exc


def add_numbers() -> str:
    r"""Trace a single agent step with a real addition tool."""
    agent = ChatAgent(
        model=(ModelPlatformType.OPENAI, ModelType.GPT_5_4_MINI),
        tools=[MathToolkit().math_add],
        max_iteration=3,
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


def main() -> None:
    r"""Run the example and flush the trace before exiting."""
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
        logger.info("Agent response: %s", add_numbers())
    finally:
        traceroot.flush()


if __name__ == "__main__":
    main()
