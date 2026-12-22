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
from unittest.mock import patch

import pytest

from camel.verifiers.base import BaseVerifier
from camel.verifiers.models import VerificationOutcome, VerificationResult


class BackwardJumpClock:
    r"""Wall clock stepping back ten seconds per read.

    Monotonic time advances a millisecond per read.
    """

    def __init__(self) -> None:
        self._wall = 1_000.0
        self._monotonic = 0.0
        self._reads = 0

    def time(self) -> float:
        self._reads += 1
        if self._reads > 1:
            self._wall -= 10.0
        return self._wall

    def monotonic(self) -> float:
        self._monotonic += 0.001
        return self._monotonic

    def sleep(self, seconds: float) -> None:
        pass


class PassingVerifier(BaseVerifier):
    r"""Verifier whose implementation always succeeds."""

    async def _setup(self, **kwargs) -> None:
        pass

    async def _cleanup(self) -> None:
        pass

    async def _verify_implementation(
        self, solution: str, reference_answer: Optional[str]
    ) -> VerificationResult:
        return VerificationResult(
            status=VerificationOutcome.SUCCESS,
            result=solution,
        )


@pytest.mark.asyncio
async def test_the_reported_duration_ignores_the_wall_clock() -> None:
    r"""``duration`` is elapsed time, not a point in time.

    ``verify`` measured how long it took with ``time.time()``, so a correction
    between the two reads produced a negative duration in the
    ``VerificationResult`` handed to the caller, and it went into the
    batch-size adaptation.
    """
    verifier = PassingVerifier(max_retries=1)
    clock = BackwardJumpClock()

    with patch("camel.verifiers.base.time", clock):
        result = await verifier.verify("2 + 2 = 4", None)

    assert result.status == VerificationOutcome.SUCCESS
    assert result.duration >= 0, f"reported a duration of {result.duration}"
