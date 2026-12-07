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
"""
Tests for the unified MCP client.
"""

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any, Optional, Union
from unittest.mock import AsyncMock, MagicMock, call

import mcp.types as types
import pytest

from camel.utils.mcp_client import (
    MCPClient,
    ServerConfig,
    TransportType,
    create_mcp_client,
    create_mcp_client_from_config_file,
)


class TestTransportType:
    """Test TransportType enum."""

    def test_transport_type_values(self):
        """Test that TransportType has expected values."""
        assert TransportType.STDIO == "stdio"
        assert TransportType.SSE == "sse"
        assert TransportType.STREAMABLE_HTTP == "streamable_http"
        assert TransportType.WEBSOCKET == "websocket"


class TestServerConfig:
    """Test ServerConfig validation and transport detection."""

    def test_stdio_config_valid(self):
        """Test valid STDIO configuration."""
        config = ServerConfig(
            command="npx",
            args=["-y", "@modelcontextprotocol/server-filesystem", "/path"],
        )
        assert config.command == "npx"
        assert config.args == [
            "-y",
            "@modelcontextprotocol/server-filesystem",
            "/path",
        ]
        assert config.transport_type == TransportType.STDIO

    def test_http_config_valid(self):
        """Test valid HTTP configuration."""
        config = ServerConfig(
            url="https://api.example.com/mcp",
            headers={"Authorization": "Bearer token"},
        )
        assert config.url == "https://api.example.com/mcp"
        assert config.headers == {"Authorization": "Bearer token"}
        assert config.transport_type == TransportType.STREAMABLE_HTTP

    def test_http_config_prefer_sse(self):
        """Test HTTP configuration with SSE preference."""
        config = ServerConfig(
            url="https://api.example.com/mcp", prefer_sse=True
        )
        assert config.transport_type == TransportType.SSE

    def test_websocket_config_valid(self):
        """Test valid WebSocket configuration."""
        config = ServerConfig(url="ws://localhost:8080/mcp")
        assert config.url == "ws://localhost:8080/mcp"
        assert config.transport_type == TransportType.WEBSOCKET

    def test_websocket_secure_config_valid(self):
        """Test valid secure WebSocket configuration."""
        config = ServerConfig(url="wss://api.example.com/mcp")
        assert config.url == "wss://api.example.com/mcp"
        assert config.transport_type == TransportType.WEBSOCKET

    def test_config_no_command_or_url(self):
        """Test that config without command or url raises ValueError."""
        with pytest.raises(
            ValueError, match="Either 'command'.*or 'url'.*must be provided"
        ):
            ServerConfig()

    def test_config_both_command_and_url(self):
        """Test that config with both command and url raises ValueError."""
        with pytest.raises(
            ValueError, match="Cannot specify both 'command' and 'url'"
        ):
            ServerConfig(command="npx", url="https://api.example.com/mcp")

    def test_unsupported_url_scheme(self):
        """Test that unsupported URL scheme raises ValueError."""
        config = ServerConfig(url="ftp://example.com/mcp")
        with pytest.raises(ValueError, match="Unsupported URL scheme"):
            _ = config.transport_type

    def test_config_defaults(self):
        """Test default configuration values."""
        config = ServerConfig(command="test")
        assert config.timeout == 30.0
        assert config.encoding == "utf-8"
        assert config.sse_read_timeout == 300.0
        assert config.terminate_on_close is True
        assert config.prefer_sse is False

    def test_config_with_optional_stdio_params(self):
        """Test STDIO config with optional parameters."""
        config = ServerConfig(
            command="python",
            args=["server.py"],
            env={"VAR": "value"},
            cwd="/tmp",
            encoding="utf-16",
        )
        assert config.command == "python"
        assert config.args == ["server.py"]
        assert config.env == {"VAR": "value"}
        assert config.cwd == "/tmp"
        assert config.encoding == "utf-16"


class TestMCPClient:
    """Test MCPClient class."""

    def test_init_with_server_config(self):
        """Test MCPClient initialization with ServerConfig."""
        config = ServerConfig(command="npx", args=["test"])
        client = MCPClient(config)
        assert client.config == config
        assert client.transport_type == TransportType.STDIO
        assert client.session is None
        assert not client.is_connected()

    def test_init_with_dict_config(self):
        """Test MCPClient initialization with dict config."""
        config_dict = {"command": "npx", "args": ["test"]}
        client = MCPClient(config_dict)
        assert isinstance(client.config, ServerConfig)
        assert client.config.command == "npx"
        assert client.config.args == ["test"]

    def test_init_with_client_info(self):
        """Test MCPClient initialization with client info."""
        config = ServerConfig(command="npx", args=["test"])
        client_info = types.Implementation(name="test-client", version="1.0.0")
        client = MCPClient(config, client_info=client_info)
        assert client.client_info == client_info

    def test_init_with_invalid_config(self):
        """Test MCPClient initialization with invalid config."""
        with pytest.raises(ValueError):
            MCPClient({})  # No command or url

    def test_transport_type_property(self):
        """Test that transport_type property works correctly."""
        # STDIO
        client1 = MCPClient({"command": "test"})
        assert client1.transport_type == TransportType.STDIO

        # HTTP
        client2 = MCPClient({"url": "https://example.com"})
        assert client2.transport_type == TransportType.STREAMABLE_HTTP

        # WebSocket
        client3 = MCPClient({"url": "ws://example.com"})
        assert client3.transport_type == TransportType.WEBSOCKET

        # SSE
        client4 = MCPClient({"url": "https://example.com", "prefer_sse": True})
        assert client4.transport_type == TransportType.SSE

    def test_session_properties(self):
        """Test session property and is_connected method."""
        config = ServerConfig(command="test")
        client = MCPClient(config)

        # Initially not connected
        assert client.session is None
        assert not client.is_connected()

        # Simulate connection by setting session
        mock_session = MagicMock()
        client._session = mock_session

        assert client.session == mock_session
        assert client.is_connected()

        # Clear session
        client._session = None
        assert client.session is None
        assert not client.is_connected()


class TestBuildFunctionParamType:
    @pytest.fixture
    def client(self):
        return MCPClient({"url": "https://example.com"})

    @pytest.mark.parametrize(
        ("input_type", "expected"),
        [
            ("string", str),
            ("integer", int),
            ("number", float),
            ("boolean", bool),
            ("array", list),
            ("object", dict),
        ],
    )
    def test_basic_primitive_types(self, client, input_type, expected):
        assert client._build_function_param_type(input_type) == expected

    def test_unknown_type_fallback(self, client):
        assert client._build_function_param_type("unknown_alien_type") == Any

    def test_optional_types(self, client):
        assert (
            client._build_function_param_type(["string", "null"])
            == Optional[str]
        )

    def test_union_types(self, client):
        assert (
            client._build_function_param_type(["string", "integer"])
            == Union[str, int]
        )

    def test_complex_union_optional(self, client):
        assert (
            client._build_function_param_type(["string", "integer", "null"])
            == Optional[Union[str, int]]
        )

    def test_edge_cases(self, client):
        assert client._build_function_param_type([]) == Any
        assert client._build_function_param_type(["null"]) == Any
        assert (
            client._build_function_param_type(["string", "unknown"])
            == Union[str, Any]
        )
        assert client._build_function_param_type(123) == Any


class TestCreateMCPClient:
    """Test create_mcp_client factory function."""

    def test_create_from_dict(self):
        """Test creating client from dict config."""
        config_dict = {"command": "npx", "args": ["test"]}
        client = create_mcp_client(config_dict)
        assert isinstance(client, MCPClient)
        assert client.config.command == "npx"
        assert client.config.args == ["test"]

    def test_create_from_server_config(self):
        """Test creating client from ServerConfig object."""
        config = ServerConfig(command="npx", args=["test"])
        client = create_mcp_client(config)
        assert isinstance(client, MCPClient)
        assert client.config == config

    def test_create_with_client_info(self):
        """Test creating client with client_info parameter."""
        config_dict = {"command": "npx", "args": ["test"]}
        client_info = types.Implementation(name="test", version="1.0")
        client = create_mcp_client(config_dict, client_info=client_info)
        assert client.client_info == client_info


class TestCreateMCPClientFromConfigFile:
    """Test create_mcp_client_from_config_file function."""

    def test_create_from_config_file(self):
        """Test creating client from config file."""
        config_data = {
            "mcpServers": {
                "filesystem": {
                    "command": "npx",
                    "args": [
                        "-y",
                        "@modelcontextprotocol/server-filesystem",
                        "/path",
                    ],
                },
                "remote-server": {
                    "url": "https://api.example.com/mcp",
                    "headers": {"Authorization": "Bearer token"},
                },
            }
        }

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False
        ) as f:
            json.dump(config_data, f)
            config_path = f.name

        try:
            client = create_mcp_client_from_config_file(
                config_path, "filesystem"
            )
            assert isinstance(client, MCPClient)
            assert client.config.command == "npx"
            assert client.config.args == [
                "-y",
                "@modelcontextprotocol/server-filesystem",
                "/path",
            ]
            assert client.transport_type == TransportType.STDIO
        finally:
            Path(config_path).unlink()

    def test_create_from_config_file_http_server(self):
        """Test creating HTTP client from config file."""
        config_data = {
            "mcpServers": {
                "remote-server": {
                    "url": "https://api.example.com/mcp",
                    "headers": {"Authorization": "Bearer token"},
                }
            }
        }

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False
        ) as f:
            json.dump(config_data, f)
            config_path = f.name

        try:
            client = create_mcp_client_from_config_file(
                config_path, "remote-server"
            )
            assert isinstance(client, MCPClient)
            assert client.config.url == "https://api.example.com/mcp"
            assert client.config.headers == {"Authorization": "Bearer token"}
            assert client.transport_type == TransportType.STREAMABLE_HTTP
        finally:
            Path(config_path).unlink()

    def test_create_from_config_file_server_not_found(self):
        """Test error when server not found in config file."""
        config_data = {
            "mcpServers": {"filesystem": {"command": "npx", "args": ["test"]}}
        }

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False
        ) as f:
            json.dump(config_data, f)
            config_path = f.name

        try:
            with pytest.raises(
                ValueError, match="Server 'nonexistent' not found"
            ):
                create_mcp_client_from_config_file(config_path, "nonexistent")
        finally:
            Path(config_path).unlink()

    def test_create_from_config_file_no_mcp_servers(self):
        """Test config file without mcpServers section."""
        config_data = {"other": "data"}

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False
        ) as f:
            json.dump(config_data, f)
            config_path = f.name

        try:
            with pytest.raises(ValueError, match="Server 'test' not found"):
                create_mcp_client_from_config_file(config_path, "test")
        finally:
            Path(config_path).unlink()

    def test_create_from_config_file_with_kwargs(self):
        """Test creating client from config file with additional kwargs."""
        config_data = {
            "mcpServers": {"test": {"command": "npx", "args": ["test"]}}
        }

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False
        ) as f:
            json.dump(config_data, f)
            config_path = f.name

        try:
            client_info = types.Implementation(name="test", version="1.0")
            client = create_mcp_client_from_config_file(
                config_path, "test", client_info=client_info
            )
            assert client.client_info == client_info
        finally:
            Path(config_path).unlink()

    def test_create_from_config_file_invalid_json(self):
        """Test creating client from invalid JSON file."""
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False
        ) as f:
            f.write("invalid json content")
            config_path = f.name

        try:
            with pytest.raises(json.JSONDecodeError):
                create_mcp_client_from_config_file(config_path, "test")
        finally:
            Path(config_path).unlink()


class TestIntegration:
    """Integration tests for the MCP client."""

    def test_stdio_server_configuration(self):
        """Test complete STDIO server configuration."""
        client = create_mcp_client(
            {
                "command": "python",
                "args": ["-m", "server"],
                "env": {"DEBUG": "1"},
                "cwd": "/tmp",
                "timeout": 60.0,
                "encoding": "utf-8",
            }
        )

        assert client.transport_type == TransportType.STDIO
        assert client.config.command == "python"
        assert client.config.args == ["-m", "server"]
        assert client.config.env == {"DEBUG": "1"}
        assert client.config.cwd == "/tmp"
        assert client.config.timeout == 60.0
        assert client.config.encoding == "utf-8"

    def test_http_server_configuration(self):
        """Test complete HTTP server configuration."""
        client = create_mcp_client(
            {
                "url": "https://api.example.com/mcp",
                "headers": {
                    "Authorization": "Bearer token",
                    "User-Agent": "test-client/1.0",
                },
                "timeout": 45.0,
                "sse_read_timeout": 600.0,
                "terminate_on_close": False,
            }
        )

        assert client.transport_type == TransportType.STREAMABLE_HTTP
        assert client.config.url == "https://api.example.com/mcp"
        assert client.config.headers["Authorization"] == "Bearer token"
        assert client.config.headers["User-Agent"] == "test-client/1.0"
        assert client.config.timeout == 45.0
        assert client.config.sse_read_timeout == 600.0
        assert client.config.terminate_on_close is False

    def test_websocket_server_configuration(self):
        """Test complete WebSocket server configuration."""
        client = create_mcp_client(
            {"url": "wss://api.example.com/mcp", "timeout": 30.0}
        )

        assert client.transport_type == TransportType.WEBSOCKET
        assert client.config.url == "wss://api.example.com/mcp"
        assert client.config.timeout == 30.0


class TestEdgeCases:
    """Test edge cases and error conditions."""

    def test_config_with_path_object(self):
        """Test config with Path object for cwd."""
        config = ServerConfig(command="python", cwd=Path("/tmp"))
        assert config.cwd == Path("/tmp")
        assert config.transport_type == TransportType.STDIO

    def test_config_with_empty_headers(self):
        """Test config with empty headers dict."""
        config = ServerConfig(url="https://api.example.com/mcp", headers={})
        assert config.headers == {}
        assert config.transport_type == TransportType.STREAMABLE_HTTP

    def test_config_edge_case_url_schemes(self):
        """Test various URL scheme edge cases."""
        # Test uppercase schemes
        config1 = ServerConfig(url="HTTP://api.example.com/mcp")
        # Note: This will actually fail because startswith() is case-sensitive
        # This is expected behavior - URLs should use lowercase schemes
        with pytest.raises(ValueError, match="Unsupported URL scheme"):
            _ = config1.transport_type

        # Test URL with port
        config2 = ServerConfig(url="https://api.example.com:8443/mcp")
        assert config2.transport_type == TransportType.STREAMABLE_HTTP

        # Test WebSocket with port
        config3 = ServerConfig(url="ws://localhost:8080/mcp")
        assert config3.transport_type == TransportType.WEBSOCKET

    def test_client_session_property_when_not_connected(self):
        """Test session property when not connected."""
        config = ServerConfig(command="test")
        client = MCPClient(config)

        assert client.session is None
        assert not client.is_connected()

    def test_invalid_transport_detection(self):
        """Test error conditions in transport type detection."""
        # Test missing command and URL - this should be caught by validation
        with pytest.raises(ValueError):
            ServerConfig()

    def test_config_validation_edge_cases(self):
        """Test additional config validation edge cases."""
        # Test that we can't have both command and URL
        with pytest.raises(ValueError, match="Cannot specify both"):
            ServerConfig(command="test", url="https://example.com")

        # Test empty command string - this should fail validation since empty string is falsy # noqa: E501
        with pytest.raises(
            ValueError, match="Either 'command'.*or 'url'.*must be provided"
        ):
            ServerConfig(command="")

        # Test empty URL string - this should also fail validation
        with pytest.raises(
            ValueError, match="Either 'command'.*or 'url'.*must be provided"
        ):
            ServerConfig(url="")

    def test_client_initialization_variations(self):
        """Test different ways to initialize the client."""
        # Test with minimal config
        client1 = MCPClient({"command": "test"})
        assert client1.config.command == "test"

        # Test with comprehensive config
        client2 = MCPClient(
            {
                "url": "wss://api.example.com/mcp",
                "timeout": 120.0,
                "sse_read_timeout": 600.0,
            }
        )
        assert client2.config.url == "wss://api.example.com/mcp"
        assert client2.config.timeout == 120.0

        # Test with client_info
        client_info = types.Implementation(name="test", version="2.0")
        client3 = MCPClient({"command": "test"}, client_info=client_info)
        assert client3.client_info.name == "test"
        assert client3.client_info.version == "2.0"


class TestSSEFallback:
    """Test StreamableHTTP -> SSE automatic fallback."""

    @pytest.mark.asyncio
    async def test_sse_fallback_on_streamablehttp_failure(self):
        """StreamableHTTP failure should trigger SSE retry."""
        from contextlib import asynccontextmanager
        from unittest.mock import AsyncMock, MagicMock, patch

        client = MCPClient(
            {"url": "http://localhost:8000/mcp", "timeout": 5.0}
        )
        assert client.config.transport_type == TransportType.STREAMABLE_HTTP

        call_log = []

        @asynccontextmanager
        async def fake_transport(override_transport=None):
            call_log.append(override_transport)
            if override_transport == TransportType.STREAMABLE_HTTP:
                raise ConnectionError("streamablehttp timed out")
            # SSE succeeds: yield fake streams
            reader = MagicMock()
            writer = MagicMock()
            yield reader, writer

        mock_session = AsyncMock()
        mock_session.initialize = AsyncMock(return_value=None)
        mock_session.list_tools = AsyncMock(return_value=MagicMock(tools=[]))
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        with (
            patch.object(
                client, "_create_transport", side_effect=fake_transport
            ),
            patch(
                "camel.utils.mcp_client.ClientSession",
                return_value=mock_session,
            ),
        ):
            await client._establish_connection()

        # Both transports were attempted in order
        assert call_log[0] == TransportType.STREAMABLE_HTTP
        assert call_log[1] == TransportType.SSE

    @pytest.mark.asyncio
    async def test_no_sse_fallback_for_stdio(self):
        """stdio transport should NOT attempt SSE fallback on failure."""
        from contextlib import asynccontextmanager
        from unittest.mock import patch

        client = MCPClient({"command": "fake-command", "timeout": 5.0})
        assert client.config.transport_type == TransportType.STDIO

        call_log = []

        @asynccontextmanager
        async def fake_transport(override_transport=None):
            call_log.append(override_transport)
            raise ConnectionError("stdio failed")
            yield  # make it a generator

        with patch.object(
            client, "_create_transport", side_effect=fake_transport
        ):
            with pytest.raises(ConnectionError):
                await client._establish_connection()

        # Only stdio was tried, no SSE fallback
        assert len(call_log) == 1
        assert call_log[0] == TransportType.STDIO

    @pytest.mark.asyncio
    async def test_error_raised_when_both_transports_fail(self):
        """If both StreamableHTTP and SSE fail, ConnectionError is raised."""
        from contextlib import asynccontextmanager
        from unittest.mock import patch

        client = MCPClient(
            {"url": "http://localhost:8000/mcp", "timeout": 5.0}
        )

        @asynccontextmanager
        async def fake_transport(override_transport=None):
            raise ConnectionError(f"{override_transport} failed")
            yield

        with patch.object(
            client, "_create_transport", side_effect=fake_transport
        ):
            with pytest.raises(ConnectionError):
                await client._establish_connection()

    @pytest.mark.asyncio
    async def test_streamablehttp_succeeds_no_fallback(self):
        """If StreamableHTTP succeeds, SSE fallback should NOT be attempted."""
        from contextlib import asynccontextmanager
        from unittest.mock import AsyncMock, MagicMock, patch

        client = MCPClient(
            {"url": "http://localhost:8000/mcp", "timeout": 5.0}
        )

        call_log = []

        @asynccontextmanager
        async def fake_transport(override_transport=None):
            call_log.append(override_transport)
            reader = MagicMock()
            writer = MagicMock()
            yield reader, writer

        mock_session = AsyncMock()
        mock_session.initialize = AsyncMock(return_value=None)
        mock_session.list_tools = AsyncMock(return_value=MagicMock(tools=[]))
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        with (
            patch.object(
                client, "_create_transport", side_effect=fake_transport
            ),
            patch(
                "camel.utils.mcp_client.ClientSession",
                return_value=mock_session,
            ),
        ):
            await client._establish_connection()

        # Only StreamableHTTP was used
        assert call_log == [TransportType.STREAMABLE_HTTP]

    @pytest.mark.asyncio
    async def test_explicit_streamablehttp_disables_sse_fallback(self):
        """Explicit StreamableHTTP config should not fall back to SSE."""
        from unittest.mock import patch

        client = MCPClient(
            {
                "url": "http://localhost:8000/mcp",
                "type": "streamable_http",
                "timeout": 5.0,
            }
        )

        call_log = []

        async def fake_try_connect(transport_type):
            call_log.append(transport_type)
            raise ConnectionError("streamablehttp timed out")

        with patch.object(
            client, "_try_connect", side_effect=fake_try_connect
        ):
            with pytest.raises(ConnectionError):
                await client._establish_connection()

        assert call_log == [TransportType.STREAMABLE_HTTP]

    @pytest.mark.asyncio
    async def test_cancelled_streamablehttp_falls_back_to_sse(self):
        """Child-task cancellation should still allow SSE fallback."""
        from unittest.mock import MagicMock, patch

        client = MCPClient(
            {"url": "http://localhost:8000/sse", "timeout": 5.0}
        )

        call_log = []

        async def fake_try_connect(transport_type):
            call_log.append(transport_type)
            if transport_type == TransportType.STREAMABLE_HTTP:
                raise asyncio.CancelledError()
            client._session = MagicMock()
            client._tools = []

        with patch.object(
            client, "_try_connect", side_effect=fake_try_connect
        ):
            await client._establish_connection()

        assert call_log == [
            TransportType.STREAMABLE_HTTP,
            TransportType.SSE,
        ]

    @pytest.mark.asyncio
    async def test_external_cancellation_is_not_swallowed(self):
        """Real task cancellation should still propagate to the caller."""
        from unittest.mock import patch

        client = MCPClient(
            {"url": "http://localhost:8000/sse", "timeout": 5.0}
        )
        started = asyncio.Event()

        async def slow_try_connect(transport_type):
            started.set()
            await asyncio.sleep(10)

        with patch.object(
            client, "_try_connect", side_effect=slow_try_connect
        ):
            task = asyncio.create_task(client._establish_connection())
            await started.wait()
            task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await task

    @pytest.mark.asyncio
    async def test_initialize_timeout_uses_config_timeout(self):
        """Handshake timeout should respect the server config timeout."""
        from contextlib import asynccontextmanager
        from unittest.mock import AsyncMock, MagicMock, patch

        client = MCPClient(
            {"url": "http://localhost:8000/mcp", "timeout": 42.0}
        )

        observed_timeouts = []

        @asynccontextmanager
        async def fake_transport(override_transport=None):
            reader = MagicMock()
            writer = MagicMock()
            yield reader, writer

        mock_session = AsyncMock()
        mock_session.initialize = AsyncMock(return_value=None)
        mock_session.list_tools = AsyncMock(return_value=MagicMock(tools=[]))
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        async def fake_wait_for(awaitable, timeout):
            observed_timeouts.append(timeout)
            return await awaitable

        with (
            patch.object(
                client, "_create_transport", side_effect=fake_transport
            ),
            patch(
                "camel.utils.mcp_client.ClientSession",
                return_value=mock_session,
            ),
            patch("asyncio.wait_for", side_effect=fake_wait_for),
        ):
            await client._try_connect(TransportType.STREAMABLE_HTTP)

        assert observed_timeouts == [42.0, 42.0]


class TestGenerateFunctionFromMCPToolContent:
    """Tests for MCP tool result content block rendering."""

    @pytest.fixture
    def client(self):
        client = MCPClient({"url": "https://example.com/mcp"})
        client._session = AsyncMock()
        return client

    def _tool(self, name: str = "multi_block_tool") -> types.Tool:
        return types.Tool(
            name=name,
            description="Returns MCP content blocks",
            inputSchema={"type": "object", "properties": {}},
        )

    @pytest.mark.asyncio
    async def test_multiple_text_blocks_preserved_in_order(self, client):
        """All text content blocks should be returned in order."""
        client._session.call_tool.return_value = types.CallToolResult(
            content=[
                types.TextContent(type="text", text="search result"),
                types.TextContent(type="text", text="citation"),
            ]
        )
        generated = client.generate_function_from_mcp_tool(self._tool())

        result = await generated.async_call()

        assert result == "search result\ncitation"

    @pytest.mark.asyncio
    async def test_single_text_block_unchanged(self, client):
        """A single text block should keep the existing output."""
        client._session.call_tool.return_value = types.CallToolResult(
            content=[types.TextContent(type="text", text="search result")]
        )
        generated = client.generate_function_from_mcp_tool(self._tool())

        result = await generated.async_call()

        assert result == "search result"

    @pytest.mark.asyncio
    async def test_empty_content_returns_existing_message(self, client):
        """Empty content should keep the existing empty-response message."""
        client._session.call_tool.return_value = types.CallToolResult(
            content=[]
        )
        generated = client.generate_function_from_mcp_tool(self._tool())

        result = await generated.async_call()

        assert result == "No data available for this request."

    @pytest.mark.asyncio
    async def test_content_block_order_is_deterministic(self, client):
        """Block order must match the MCP result content list order."""
        client._session.call_tool.return_value = types.CallToolResult(
            content=[
                types.TextContent(type="text", text="first"),
                types.TextContent(type="text", text="second"),
                types.TextContent(type="text", text="third"),
            ]
        )
        generated = client.generate_function_from_mcp_tool(self._tool())

        result = await generated.async_call()

        assert result == "first\nsecond\nthird"
        assert result.split("\n") == ["first", "second", "third"]


class TestToolsListPagination:
    r"""``tools/list`` pagination must be followed to the last page (#4593).

    The MCP spec lets a server split ``tools/list`` across pages and expects
    the client to send the returned ``nextCursor`` back until the server stops
    returning one. Reading only the first page silently drops every later
    tool.
    """

    @staticmethod
    def _tool(name: str) -> types.Tool:
        return types.Tool(
            name=name,
            description="",
            inputSchema={"type": "object", "properties": {}},
        )

    @classmethod
    def _session(cls, pages: list) -> AsyncMock:
        session = AsyncMock()
        session.initialize = AsyncMock(return_value=None)
        session.list_tools = AsyncMock(side_effect=pages)
        return session

    @pytest.mark.asyncio
    async def test_connect_loads_every_tools_page(self):
        """Connecting must collect tools from all pages, not only the first."""
        from contextlib import asynccontextmanager
        from unittest.mock import patch

        client = MCPClient({"command": "fake-command", "timeout": 5.0})
        page_one = types.ListToolsResult(
            tools=[self._tool("first")], nextCursor="page-2"
        )
        page_two = types.ListToolsResult(
            tools=[self._tool("second")], nextCursor=None
        )
        mock_session = self._session([page_one, page_two])
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        @asynccontextmanager
        async def fake_transport(override_transport=None):
            yield MagicMock(), MagicMock()

        with (
            patch.object(
                client, "_create_transport", side_effect=fake_transport
            ),
            patch(
                "camel.utils.mcp_client.ClientSession",
                return_value=mock_session,
            ),
        ):
            await client._establish_connection()

        assert [tool.name for tool in client._tools] == ["first", "second"]
        assert mock_session.list_tools.await_args_list == [
            call(cursor=None),
            call(cursor="page-2"),
        ]

    @pytest.mark.asyncio
    async def test_list_mcp_tools_merges_every_page(self):
        """The result must contain the union of every page and no cursor."""
        client = MCPClient({"command": "fake-command"})
        page_one = types.ListToolsResult(
            tools=[self._tool("first")], nextCursor="page-2"
        )
        page_two = types.ListToolsResult(
            tools=[self._tool("second")], nextCursor=None
        )
        client._session = self._session([page_one, page_two])

        result = await client.list_mcp_tools()

        assert [tool.name for tool in result.tools] == ["first", "second"]
        assert result.nextCursor is None

    @pytest.mark.asyncio
    async def test_repeated_cursor_terminates_instead_of_looping(self):
        """A server that repeats a cursor must not cause an endless request."""
        client = MCPClient({"command": "fake-command"})
        stuck = types.ListToolsResult(
            tools=[self._tool("looping")], nextCursor="same-cursor"
        )
        client._session = self._session([stuck, stuck, stuck])

        result = await client.list_mcp_tools()

        assert [tool.name for tool in result.tools] == ["looping", "looping"]
        assert client._session.list_tools.await_count == 2


if __name__ == "__main__":
    pytest.main([__file__])
