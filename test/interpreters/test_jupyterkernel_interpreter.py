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

import pytest

from camel.interpreters import JupyterKernelInterpreter
from camel.interpreters.interpreter_error import InterpreterError


@pytest.fixture
def interpreter():
    return JupyterKernelInterpreter(
        require_confirm=False, print_stdout=True, print_stderr=True
    )


def test_run_bash_code(interpreter: JupyterKernelInterpreter):
    code = """
#!/bin/bash

fibonacci() {
    local n=$1
    if [[ $n -le 1 ]]; then
        echo $n
    else
        local a=$(fibonacci $((n - 1)))
        local b=$(fibonacci $((n - 2)))
        echo $((a + b))
    fi
}

fibonacci 10
"""
    result = interpreter.run(code, "bash")
    assert "55" in result


def test_run_bash_stderr(interpreter: JupyterKernelInterpreter):
    code = """
#!/bin/bash

undefined_command 123
"""
    result = interpreter.run(code, "bash")
    assert "CalledProcessError: Command" in result


def test_run_python_code(interpreter: JupyterKernelInterpreter):
    code = """
def add(a, b):
    return a + b

def multiply(a, b):
    return a * b

def subtract(a, b):
    return a - b

def main():
    a = 10
    b = 20
    operation = subtract
    result = operation(a, b)
    print(result)

if __name__ == "__main__":
    main()
"""
    result = interpreter.run(code, "python")
    assert "-10" in result


def test_run_python_stderr(interpreter: JupyterKernelInterpreter):
    code = """
def divide(a, b):
    return a / b

def main():
    result = divide(10, 0)
    print(result)

if __name__ == "__main__":
    main()
"""
    result = interpreter.run(code, "python")
    assert "ZeroDivisionError: division by zero" in result


def _stub_kernel(monkeypatch, interpreter, calls):
    r"""Replace kernel startup and execution so no real kernel is needed."""
    monkeypatch.setattr(
        interpreter, "_initialize_if_needed", lambda: calls.append("init")
    )
    monkeypatch.setattr(
        interpreter,
        "_execute",
        lambda code, timeout: calls.append(("execute", code))
        or f"executed:{code}",
    )


def test_run_declined_does_not_start_kernel(monkeypatch):
    interpreter = JupyterKernelInterpreter(require_confirm=True)
    calls = []
    _stub_kernel(monkeypatch, interpreter, calls)
    prompts = []
    monkeypatch.setattr(
        "builtins.input", lambda prompt="": prompts.append(prompt) or "n"
    )

    with pytest.raises(InterpreterError) as exc_info:
        interpreter.run("print('sensitive')")

    assert "Execution halted" in str(exc_info.value)
    assert len(prompts) == 1
    assert calls == [], "kernel must not start before confirmation"


def test_execute_command_declined_does_not_start_kernel(monkeypatch):
    interpreter = JupyterKernelInterpreter(require_confirm=True)
    calls = []
    _stub_kernel(monkeypatch, interpreter, calls)
    prompts = []
    monkeypatch.setattr(
        "builtins.input", lambda prompt="": prompts.append(prompt) or "n"
    )

    with pytest.raises(InterpreterError) as exc_info:
        interpreter.execute_command("touch /tmp/should-not-exist")

    assert "Execution halted" in str(exc_info.value)
    assert len(prompts) == 1
    assert calls == [], "kernel must not start before confirmation"


def test_run_accepted_executes_code(monkeypatch):
    interpreter = JupyterKernelInterpreter(require_confirm=True)
    calls = []
    _stub_kernel(monkeypatch, interpreter, calls)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")

    result = interpreter.run("print('ok')")

    assert result == "executed:print('ok')"
    assert calls == ["init", ("execute", "print('ok')")]


def test_confirmation_reprompts_on_invalid_input(monkeypatch):
    interpreter = JupyterKernelInterpreter(require_confirm=True)
    calls = []
    _stub_kernel(monkeypatch, interpreter, calls)
    answers = iter(["maybe", "y"])
    prompts = []
    monkeypatch.setattr(
        "builtins.input",
        lambda prompt="": prompts.append(prompt) or next(answers),
    )

    result = interpreter.run("print('ok')")

    assert result == "executed:print('ok')"
    assert prompts == ["Running code? [y/N]:", "Running code? [y/N]:"]


def test_no_confirmation_when_disabled(monkeypatch):
    interpreter = JupyterKernelInterpreter(require_confirm=False)
    calls = []
    _stub_kernel(monkeypatch, interpreter, calls)

    def unexpected_prompt(prompt=""):
        pytest.fail("confirmation prompt shown when require_confirm=False")

    monkeypatch.setattr("builtins.input", unexpected_prompt)

    result = interpreter.run("print('ok')")

    assert result == "executed:print('ok')"
    assert calls == ["init", ("execute", "print('ok')")]
