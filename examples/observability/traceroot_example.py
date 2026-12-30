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

r"""Trace a tool call with traceroot. See README_traceroot.md for setup."""

import os

from camel.agents import ChatAgent
from camel.models import ModelFactory
from camel.toolkits import MathToolkit
from camel.types import ModelPlatformType, ModelType
from camel.utils import get_traceroot_status


def main() -> None:
    r"""Create a model with tracing enabled through the environment."""
    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("Set OPENAI_API_KEY before running this example.")

    model = ModelFactory.create(
        model_platform=ModelPlatformType.OPENAI,
        model_type=ModelType.GPT_5_4_MINI,
    )
    status = get_traceroot_status()
    print(f"traceroot status: {status['reason']}")
    if not status["configured"]:
        raise SystemExit("Check the traceroot setup in README_traceroot.md.")

    import traceroot  # type: ignore[import]

    try:
        agent = ChatAgent(
            model=model, tools=[MathToolkit().math_add], max_iteration=3
        )
        response = agent.step(
            "Use math_add once to add 222991 and 1111. "
            "Return only the digits of the result."
        )
        if response.msg is None:
            raise SystemExit(
                "Expected one final answer. Check the trace in traceroot."
            )
        print(response.msg.content)
    finally:
        traceroot.flush()


if __name__ == "__main__":
    main()
