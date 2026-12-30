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

from camel.toolkits import HumanToolkit


def test_ask_human_via_console_waits_past_timeout(monkeypatch):
    toolkit = HumanToolkit(timeout=0.05)

    assert getattr(
        HumanToolkit.ask_human_via_console, "_manual_timeout", False
    )

    def slow_input(_prompt):
        time.sleep(0.15)
        return "confirmed"

    monkeypatch.setattr("builtins.input", slow_input)
    assert toolkit.ask_human_via_console("Proceed?") == "confirmed"
