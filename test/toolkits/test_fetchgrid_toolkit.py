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
from unittest.mock import MagicMock, patch

import pytest
import requests

from camel.toolkits import FetchGridToolkit


class TestFetchGridToolkitInitialization:
    r"""Test cases for FetchGridToolkit initialization."""

    def test_init_with_explicit_api_key(self):
        toolkit = FetchGridToolkit(
            api_key="fg_test_123",
            base_url="https://api.fetchgrid.cc/",
            timeout=15.0,
        )
        assert toolkit.api_key == "fg_test_123"
        assert toolkit.base_url == "https://api.fetchgrid.cc"
        assert toolkit.timeout == 15.0

    def test_init_with_env_api_key(self, monkeypatch):
        monkeypatch.setenv("FETCHGRID_API_KEY", "fg_env_456")
        toolkit = FetchGridToolkit()
        assert toolkit.api_key == "fg_env_456"
        assert toolkit.base_url == "https://api.fetchgrid.cc"

    def test_init_missing_api_key_raises(self, monkeypatch):
        monkeypatch.delenv("FETCHGRID_API_KEY", raising=False)
        with pytest.raises(ValueError, match="FETCHGRID_API_KEY"):
            FetchGridToolkit()

    def test_init_whitespace_api_key_raises(self):
        with pytest.raises(ValueError, match="FETCHGRID_API_KEY"):
            FetchGridToolkit(api_key="   ")

    def test_init_empty_base_url_raises(self):
        with pytest.raises(ValueError, match="base_url"):
            FetchGridToolkit(api_key="fg_test_123", base_url="   ")

    def test_get_tools_returns_eight_tools(self):
        toolkit = FetchGridToolkit(api_key="fg_test_123")
        tools = toolkit.get_tools()
        names = [tool.get_function_name() for tool in tools]
        assert len(tools) == 8
        assert names == [
            "get_instagram_profile",
            "get_instagram_posts",
            "get_instagram_reels",
            "get_instagram_post_detail",
            "get_instagram_comments",
            "get_instagram_account_about",
            "search_instagram_users",
            "search_instagram_reels",
        ]


class TestFetchGridToolkitRequests:
    r"""Test cases for FetchGridToolkit API methods."""

    @pytest.fixture
    def toolkit(self) -> FetchGridToolkit:
        return FetchGridToolkit(api_key="fg_test_key")

    @staticmethod
    def _mock_response(status_code: int = 200, json_data=None, text: str = ""):
        resp = MagicMock()
        resp.status_code = status_code
        resp.text = text
        if isinstance(json_data, Exception):
            resp.json.side_effect = json_data
        else:
            resp.json.return_value = json_data
        return resp

    @patch("camel.toolkits.fetchgrid_toolkit.requests.post")
    def test_get_instagram_profile_strips_at_prefix(self, mock_post, toolkit):
        mock_post.return_value = self._mock_response(
            200,
            {"ok": True, "data": {"username": "nike", "follower_count": 100}},
        )
        result = toolkit.get_instagram_profile("@nike", basic=True)
        assert result["ok"] is True
        assert result["data"]["username"] == "nike"
        mock_post.assert_called_once_with(
            "https://api.fetchgrid.cc/v1/instagram/profile",
            json={"username": "nike", "basic": True},
            headers={
                "Authorization": "Bearer fg_test_key",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=30.0,
        )

    @patch("camel.toolkits.fetchgrid_toolkit.requests.post")
    def test_get_instagram_posts_clamps_limit_and_cursor(
        self, mock_post, toolkit
    ):
        mock_post.return_value = self._mock_response(
            200, {"ok": True, "data": {"items": []}}
        )
        result = toolkit.get_instagram_posts(
            "nike", limit=999, cursor="next_abc"
        )
        assert result["ok"] is True
        _, kwargs = mock_post.call_args
        assert kwargs["json"] == {
            "username": "nike",
            "limit": 50,
            "cursor": "next_abc",
        }

    @patch("camel.toolkits.fetchgrid_toolkit.requests.post")
    def test_get_instagram_reels(self, mock_post, toolkit):
        mock_post.return_value = self._mock_response(
            200, {"ok": True, "data": {"items": [{"code": "R1"}]}}
        )
        result = toolkit.get_instagram_reels("nike", limit=5)
        assert result["data"]["items"][0]["code"] == "R1"
        _, kwargs = mock_post.call_args
        assert kwargs["json"] == {"username": "nike", "limit": 5}

    @patch("camel.toolkits.fetchgrid_toolkit.requests.post")
    def test_get_instagram_post_detail_shortcode_and_url(
        self, mock_post, toolkit
    ):
        mock_post.return_value = self._mock_response(
            200, {"ok": True, "data": {"code": "C8abc123"}}
        )
        toolkit.get_instagram_post_detail("C8abc123")
        assert mock_post.call_args[1]["json"] == {"code": "C8abc123"}

        url = "https://www.instagram.com/reel/C8abc123/"
        toolkit.get_instagram_post_detail(url)
        assert mock_post.call_args[1]["json"] == {"url": url}

    @patch("camel.toolkits.fetchgrid_toolkit.requests.post")
    def test_get_instagram_comments(self, mock_post, toolkit):
        mock_post.return_value = self._mock_response(
            200, {"ok": True, "data": {"comments": []}}
        )
        url = "https://www.instagram.com/p/C8abc123/"
        result = toolkit.get_instagram_comments(url, limit=10, cursor="cur_1")
        assert result["ok"] is True
        assert mock_post.call_args[1]["json"] == {
            "url": url,
            "limit": 10,
            "cursor": "cur_1",
        }

    @patch("camel.toolkits.fetchgrid_toolkit.requests.post")
    def test_get_instagram_account_about(self, mock_post, toolkit):
        mock_post.return_value = self._mock_response(
            200, {"ok": True, "data": {"country": "United States"}}
        )
        result = toolkit.get_instagram_account_about("nike")
        assert result["data"]["country"] == "United States"
        assert mock_post.call_args[0][0].endswith("/v1/instagram/about")

    @patch("camel.toolkits.fetchgrid_toolkit.requests.post")
    def test_search_users_and_reels(self, mock_post, toolkit):
        mock_post.return_value = self._mock_response(
            200, {"ok": True, "data": {"items": []}}
        )
        assert toolkit.search_instagram_users("running", limit=15)["ok"]
        assert mock_post.call_args[0][0].endswith("/v1/instagram/search/users")
        assert toolkit.search_instagram_reels("marathon", limit=10)["ok"]
        assert mock_post.call_args[0][0].endswith("/v1/instagram/search/reels")

    def test_empty_input_validation(self, toolkit):
        assert "error" in toolkit.get_instagram_profile("   ")
        assert "error" in toolkit.get_instagram_posts("@")
        assert "error" in toolkit.get_instagram_reels("")
        assert "error" in toolkit.get_instagram_post_detail(" ")
        assert "error" in toolkit.get_instagram_comments("")
        assert "error" in toolkit.get_instagram_account_about(" ")
        assert "error" in toolkit.search_instagram_users(" ")
        assert "error" in toolkit.search_instagram_reels("")

    @patch("camel.toolkits.fetchgrid_toolkit.requests.post")
    def test_http_and_network_error_handling(self, mock_post, toolkit):
        mock_post.return_value = self._mock_response(
            401,
            {"ok": False, "error": {"message": "Invalid API key"}},
        )
        err = toolkit.get_instagram_profile("nike")
        assert err["status_code"] == 401
        assert "Invalid API key" in err["error"]

        mock_post.side_effect = requests.Timeout("timed out")
        net_err = toolkit.get_instagram_profile("nike")
        assert "timed out" in net_err["error"]
