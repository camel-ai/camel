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

import time as real_time
from unittest.mock import MagicMock, patch

import pytest
import requests

from camel.models.sglang_model import _wait_for_server


class ForwardJumpClock:
    r"""Wall clock jumping forward after the first read, monotonic
    advancing one second per read."""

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

    def sleep(self, seconds: float) -> None:
        pass

    def __getattr__(self, name: str):
        return getattr(real_time, name)


def _error_response() -> MagicMock:
    response = MagicMock()
    response.status_code = 503
    return response


def test_the_wait_does_not_end_on_the_first_poll_after_a_clock_jump() -> None:
    r"""``timeout`` is elapsed time, so it must not follow the wall clock.

    A wall clock that steps forward between the deadline check and the next
    poll makes the very first pass believe the timeout has passed, so starting
    a local SGLang server fails with a ``TimeoutError`` although no time went
    by.
    """
    polls: list[int] = []

    def answer_with_an_error(*args: object, **kwargs: object) -> MagicMock:
        polls.append(len(polls))
        return _error_response()

    with patch("requests.get", answer_with_an_error):
        with patch("camel.models.sglang_model.time", ForwardJumpClock()):
            with pytest.raises(TimeoutError):
                _wait_for_server("http://127.0.0.1:1", timeout=3)

    assert (
        len(polls) > 1
    ), "the wait ended on its first poll, so it followed the wall clock"


def test_an_error_response_is_polled_once_per_second() -> None:
    r"""A non-200 answer used to loop without sleeping."""
    calls: list[int] = []

    def answer_with_an_error(*args: object, **kwargs: object) -> MagicMock:
        calls.append(len(calls))
        return _error_response()

    with patch("requests.get", answer_with_an_error):
        with pytest.raises(TimeoutError):
            _wait_for_server("http://127.0.0.1:1", timeout=1)

    assert (
        len(calls) <= 5
    ), f"polled {len(calls)} times within one second of timeout"


def test_a_ready_server_returns_after_the_settle_sleep() -> None:
    r"""The success path keeps its five second settle sleep."""
    response = MagicMock()
    response.status_code = 200
    sleeps: list[float] = []

    class RecordingClock(ForwardJumpClock):
        def sleep(self, seconds: float) -> None:
            sleeps.append(seconds)

    with patch("requests.get", return_value=response):
        with patch("camel.models.sglang_model.time", RecordingClock()):
            _wait_for_server("http://127.0.0.1:1", timeout=1)

    assert sleeps == [5]


def test_requests_exceptions_are_retried_until_the_deadline() -> None:
    r"""An unreachable server has to keep polling, then raise."""
    attempts: list[int] = []

    def refuse(*args: object, **kwargs: object) -> None:
        attempts.append(len(attempts))
        raise requests.exceptions.ConnectionError("refused")

    with patch("requests.get", refuse):
        with patch("camel.models.sglang_model.time", ForwardJumpClock()):
            with pytest.raises(TimeoutError):
                _wait_for_server("http://127.0.0.1:1", timeout=2)

    assert len(attempts) > 1
