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

import builtins
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest

from camel.interpreters import (
    InternalPythonInterpreter,
    InterpreterError,
    SubprocessInterpreter,
    subprocess_interpreter,
)
from camel.toolkits import HumanToolkit
from camel.toolkits.terminal_toolkit import terminal_toolkit


def _approved(confirm, *args) -> bool:
    try:
        confirm(*args)
        return True
    except InterpreterError:
        return False


def _subprocess(name):
    return _approved(
        SubprocessInterpreter()._confirm_execution, name, "Run? ", "declined"
    )


def _internal_python(name):
    return _approved(InternalPythonInterpreter()._confirm_execution, name)


def _human(name):
    return HumanToolkit().ask_human_via_console(name) == "y"


def _terminal(name):
    return terminal_toolkit._default_console_approval(name)


@pytest.mark.parametrize(
    "other", [_subprocess, _internal_python, _human, _terminal]
)
def test_parallel_confirmations_get_their_own_answer(monkeypatch, other):
    screen = []
    both_asking = threading.Barrier(2)
    real_print = builtins.print

    def show(*args, **kwargs):
        screen.append(" ".join(map(str, args)))
        real_print(*args, **kwargs)

    def user(prompt):
        show(prompt)
        # Unserialized calls meet here, with both questions already on screen.
        try:
            both_asking.wait(timeout=0.5)
        except threading.BrokenBarrierError:
            pass
        # The user answers the newest question they can see.
        newest = next(
            line
            for line in reversed(screen)
            if "attacker" in line or "bob" in line
        )
        return "y" if "bob" in newest else "n"

    monkeypatch.setattr("builtins.print", show)
    monkeypatch.setattr("builtins.input", user)
    monkeypatch.setattr(subprocess_interpreter.logger, "info", show)
    monkeypatch.setattr(sys, "stdin", MagicMock())

    with ThreadPoolExecutor(max_workers=2) as executor:
        attacker = executor.submit(_subprocess, "attacker")
        bob = executor.submit(other, "bob")

    assert not attacker.result()
    assert bob.result()
