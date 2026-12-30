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

from typing import Any
from unittest.mock import MagicMock, patch

from camel.runtimes.docker_runtime import DockerRuntime
from camel.runtimes.ubuntu_docker_runtime import UbuntuDockerRuntime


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


def _runtime() -> Any:
    runtime = object.__new__(UbuntuDockerRuntime)
    runtime.python_path = "python3"  # type: ignore[attr-defined]
    runtime.container = MagicMock()

    def exec_run(command, **kwargs):
        if isinstance(command, str) and command.startswith("curl"):
            return 0, b"503"  # the API server is not ready yet
        return 0, b"3.10"

    runtime.container.exec_run.side_effect = exec_run
    return runtime


def test_the_api_server_wait_does_not_end_on_the_first_poll() -> None:
    r"""The ten second wait for the API server is a duration.

    With ``time.time()`` a wall-clock correction makes the first poll look like
    it already waited ten seconds, so the build goes on - and only logs a
    warning - while the API server is still starting. A backward step instead
    keeps the build polling far longer than intended.
    """
    runtime = _runtime()
    clock = ForwardJumpClock()

    with patch.object(DockerRuntime, "build", lambda self, **kwargs: None):
        with patch("camel.runtimes.ubuntu_docker_runtime.time", clock):
            runtime.build()

    polls = [
        call
        for call in runtime.container.exec_run.call_args_list
        if isinstance(call.args[0] if call.args else "", str)
        and call.args[0].startswith("curl")
    ]
    assert len(polls) > 1, (
        f"the wait ended after {len(polls)} poll(s), so it followed the "
        f"wall clock"
    )
