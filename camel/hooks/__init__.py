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
"""Optional Agent Hooks (AGENT-HOOKS-0.1) governance integration for CAMEL."""

from camel.hooks.agent_hooks import (
    BLOCKED_TOOL_CALL_MESSAGE,
    BLOCKED_TOOL_RESULT_MESSAGE,
    CAMEL_HOST_SURFACE_CAPABILITIES,
    CAMEL_INTERCEPTOR_KIND,
    AgentHooksConfig,
    AgentHooksWriteBackError,
    InterceptorBinding,
    create_agent_hooks_config,
    create_agent_hooks_config_from_declaration,
    create_agent_hooks_config_from_emitter,
)

__all__ = [
    "BLOCKED_TOOL_CALL_MESSAGE",
    "BLOCKED_TOOL_RESULT_MESSAGE",
    "CAMEL_HOST_SURFACE_CAPABILITIES",
    "CAMEL_INTERCEPTOR_KIND",
    "AgentHooksConfig",
    "AgentHooksWriteBackError",
    "InterceptorBinding",
    "create_agent_hooks_config",
    "create_agent_hooks_config_from_declaration",
    "create_agent_hooks_config_from_emitter",
]
