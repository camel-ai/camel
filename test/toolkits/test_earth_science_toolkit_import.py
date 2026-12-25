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
import os
import subprocess
import sys

# Runs in a fresh interpreter so the module is really imported from scratch.
# The audit hook also catches mkdir of a hardcoded path that already exists.
SCRIPT = """
import sys, tempfile
from pathlib import Path

created = []
sys.addaudithook(
    lambda event, args: event == 'os.mkdir'
    and 'earth_science' in str(args[0])
    and created.append(str(args[0]))
)

from camel.toolkits import earth_science_toolkit

expected = Path(tempfile.gettempdir()) / 'earth_science'
assert not created, created
assert not expected.exists()

assert earth_science_toolkit.TEMP_DIR / 'a.tif' == expected / 'a.tif'
assert expected.is_dir()
"""


def test_import_does_not_create_temp_dir(tmp_path):
    env = {**os.environ, 'TMPDIR': str(tmp_path)}
    result = subprocess.run(
        [sys.executable, '-c', SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
