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

import time
from typing import Any, Dict
from unittest.mock import patch

import pytest

from camel.toolkits.meshy_toolkit import MeshyToolkit


@pytest.fixture(autouse=True)
def _api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    r"""The toolkit needs a key to be built; it is never used here."""
    monkeypatch.setenv("MESHY_API_KEY", "test-key")


class ForwardJumpClock:
    r"""Wall clock jumping forward after the first read.

    Monotonic time advances one second per read.
    """

    def __init__(self) -> None:
        self._wall = 1_000.0
        self._monotonic = 0.0
        self._reads = 0

    def time(self) -> float:
        self._reads += 1
        if self._reads > 1:
            self._wall += 10_000.0
        return self._wall

    def monotonic(self) -> float:
        self._monotonic += 1.0
        return self._monotonic


class SteadyClock(ForwardJumpClock):
    r"""Both clocks agree and advance slowly."""

    def time(self) -> float:
        self._monotonic += 0.1
        return self._monotonic


def _wait(
    toolkit: MeshyToolkit, timeout: int, clock: ForwardJumpClock | None = None
) -> Dict[str, Any]:
    clock = clock or ForwardJumpClock()
    with patch.object(time, "time", clock.time):
        with patch.object(time, "monotonic", clock.monotonic):
            with patch.object(time, "sleep", lambda seconds: None):
                return toolkit.wait_for_task_completion(
                    "task", polling_interval=1, timeout=timeout
                )


def test_the_wait_does_not_end_on_the_first_poll_after_a_clock_jump() -> None:
    r"""``timeout`` is elapsed time, so it must not follow the wall clock.

    A wall clock that steps forward between the deadline check and the status
    request makes the first pass believe the task has been running for hours,
    so every generation fails with ``TimeoutError`` although nothing went by.
    """
    toolkit = MeshyToolkit()
    polls: list[int] = []

    def still_running(task_id: str) -> Dict[str, Any]:
        polls.append(len(polls))
        return {"status": "IN_PROGRESS"}

    toolkit.get_task_status = still_running  # type: ignore[method-assign]

    with pytest.raises(TimeoutError):
        _wait(toolkit, timeout=3)

    assert (
        len(polls) > 1
    ), "the wait ended on its first poll, so it followed the wall clock"


def test_a_finished_task_is_returned() -> None:
    r"""The success path is unchanged."""
    toolkit = MeshyToolkit()
    toolkit.get_task_status = lambda task_id: {"status": "SUCCEEDED"}  # type: ignore[method-assign]

    assert _wait(toolkit, timeout=3, clock=SteadyClock()) == {
        "status": "SUCCEEDED"
    }


def test_a_failed_task_still_raises() -> None:
    r"""The failure path is unchanged."""
    toolkit = MeshyToolkit()
    toolkit.get_task_status = lambda task_id: {"status": "FAILED"}  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="FAILED"):
        _wait(toolkit, timeout=3, clock=SteadyClock())
