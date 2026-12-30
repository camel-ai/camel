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

import subprocess
from unittest.mock import MagicMock, patch

from camel.toolkits.web_deploy_toolkit import WebDeployToolkit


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

    def sleep(self, seconds: float) -> None:
        pass


def _toolkit() -> WebDeployToolkit:
    toolkit = object.__new__(WebDeployToolkit)
    toolkit.server_instances = {}  # type: ignore[attr-defined]
    toolkit._validate_port = lambda port: port  # type: ignore[method-assign]
    toolkit._save_server_registry = lambda: None  # type: ignore[method-assign]
    return toolkit


def test_the_static_server_start_wait_polls_after_a_clock_jump(
    tmp_path,
) -> None:
    r"""The five second wait for the port to become busy is a duration.

    With ``time.time()`` a wall-clock correction makes the first poll look like
    it already waited five seconds, so the freshly started server is terminated
    and the deployment reports ``Server failed to start`` although it was still
    booting. A backward step keeps the toolkit waiting far longer than that.
    """
    toolkit = _toolkit()
    polls: list[int] = []

    def still_free(port: int) -> bool:
        polls.append(port)
        return True  # the server never claims the port within this test

    toolkit._is_port_available = still_free  # type: ignore[method-assign]
    process = MagicMock()
    clock = ForwardJumpClock()

    with patch.object(subprocess, "Popen", return_value=process):
        with patch("camel.toolkits.web_deploy_toolkit.time", clock):
            result = toolkit._serve_static_files(str(tmp_path), 8123)

    assert result["success"] is False
    process.terminate.assert_called_once()
    assert len(polls) > 1, (
        f"the wait ended after {len(polls)} poll(s), so it followed the "
        f"wall clock"
    )
