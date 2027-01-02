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
from typing import Any

import requests

from camel.logger import get_logger
from camel.toolkits.base import BaseToolkit
from camel.toolkits.function_tool import FunctionTool
from camel.utils import MCPServer, api_keys_required

logger = get_logger(__name__)


@MCPServer()
class FetchGridToolkit(BaseToolkit):
    r"""A toolkit for retrieving structured public Instagram data using the
    FetchGrid API.

    Supports public profile metadata, timeline posts, Reels metrics, single
    post or Reel details, comments, account transparency (country/about),
    and public user or Reel search.

    Args:
        api_key (Optional[str], optional): The FetchGrid API key. If not
            provided, ``FETCHGRID_API_KEY`` is read from the environment.
            (default: :obj:`None`)
        base_url (str, optional): Base URL for the FetchGrid API.
            (default: :obj:`"https://api.fetchgrid.cc"`)
        timeout (Optional[float], optional): Request timeout in seconds.
            (default: :obj:`30.0`)
    """

    @api_keys_required(
        [
            ("api_key", "FETCHGRID_API_KEY"),
        ]
    )
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = "https://api.fetchgrid.cc",
        timeout: float | None = 30.0,
    ) -> None:
        super().__init__(timeout=timeout)
        resolved_key = (
            api_key or os.environ.get("FETCHGRID_API_KEY") or ""
        ).strip()
        if not resolved_key:
            raise ValueError("FETCHGRID_API_KEY must not be empty.")
        clean_base_url = base_url.strip().rstrip("/")
        if not clean_base_url:
            raise ValueError("base_url must not be empty.")
        self.api_key = resolved_key
        self.base_url = clean_base_url

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        r"""Send an authenticated POST request to the FetchGrid API.

        Args:
            path (str): API endpoint path starting with ``/``.
            payload (Dict[str, Any]): JSON request body.

        Returns:
            Dict[str, Any]: Parsed JSON response or an ``{"error": ...}``
                dictionary on failure.
        """
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        req_timeout = self.timeout if self.timeout is not None else 30.0
        try:
            response = requests.post(
                url,
                json=payload,
                headers=headers,
                timeout=req_timeout,
            )
        except requests.RequestException as exc:
            logger.error(f"FetchGrid request error on {path}: {exc}")
            return {"error": f"FetchGrid request failed: {exc!s}"}

        try:
            body: Any = response.json()
        except ValueError:
            body = None

        if response.status_code != 200:
            detail = ""
            if isinstance(body, dict):
                err = body.get("error")
                if isinstance(err, dict):
                    detail = str(err.get("message") or err.get("code") or "")
                elif err:
                    detail = str(err)
                elif body.get("message"):
                    detail = str(body["message"])
            elif response.text:
                detail = response.text[:200]
            msg = f"FetchGrid API error {response.status_code}"
            if detail:
                msg = f"{msg}: {detail}"
            logger.error(msg)
            return {"error": msg, "status_code": response.status_code}

        if not isinstance(body, dict):
            return {"error": "Unexpected non-JSON-object response."}
        return body

    def _clean_handle(self, username: str) -> str:
        r"""Normalize an Instagram handle or profile identifier."""
        cleaned = username.strip()
        if cleaned.startswith("@"):
            cleaned = cleaned[1:].strip()
        return cleaned

    def get_instagram_profile(
        self,
        username: str,
        basic: bool = False,
    ) -> dict[str, Any]:
        r"""Retrieve public Instagram profile metadata and creator stats.

        Args:
            username (str): Instagram handle (e.g., ``"nike"``), numeric user
                ID, or profile URL.
            basic (bool, optional): Whether to request lightweight profile
                metrics. (default: :obj:`False`)

        Returns:
            Dict[str, Any]: Profile metadata including follower count,
                biography, verification status, external links, and category,
                or an error dictionary.
        """
        target = self._clean_handle(username)
        if not target:
            return {"error": "username is required."}
        payload: dict[str, Any] = {"username": target}
        if basic:
            payload["basic"] = True
        return self._post("/v1/instagram/profile", payload)

    def get_instagram_posts(
        self,
        username: str,
        limit: int = 12,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        r"""List public timeline posts for an Instagram account.

        Args:
            username (str): Instagram handle, numeric user ID, or profile URL.
            limit (int, optional): Maximum number of posts to return
                (1 to 50). (default: :obj:`12`)
            cursor (Optional[str], optional): Pagination cursor returned by a
                previous call. (default: :obj:`None`)

        Returns:
            Dict[str, Any]: List of public timeline posts and pagination info,
                or an error dictionary.
        """
        target = self._clean_handle(username)
        if not target:
            return {"error": "username is required."}
        clamped_limit = max(1, min(int(limit), 50))
        payload: dict[str, Any] = {
            "username": target,
            "limit": clamped_limit,
        }
        if cursor:
            payload["cursor"] = cursor
        return self._post("/v1/instagram/posts", payload)

    def get_instagram_reels(
        self,
        username: str,
        limit: int = 12,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        r"""List public Instagram Reels with play, like, and comment counts.

        Args:
            username (str): Instagram handle (e.g., ``"nike"``).
            limit (int, optional): Maximum number of Reels to return
                (1 to 50). (default: :obj:`12`)
            cursor (Optional[str], optional): Pagination cursor returned by a
                previous call. (default: :obj:`None`)

        Returns:
            Dict[str, Any]: List of public Reels with engagement metrics and
                pagination cursor, or an error dictionary.
        """
        target = self._clean_handle(username)
        if not target:
            return {"error": "username is required."}
        clamped_limit = max(1, min(int(limit), 50))
        payload: dict[str, Any] = {
            "username": target,
            "limit": clamped_limit,
        }
        if cursor:
            payload["cursor"] = cursor
        return self._post("/v1/instagram/reels", payload)

    def get_instagram_post_detail(
        self,
        code_or_url: str,
    ) -> dict[str, Any]:
        r"""Retrieve full metadata and engagement stats for a single public
        Instagram post or Reel.

        Args:
            code_or_url (str): Instagram post/Reel shortcode (e.g.,
                ``"C8abc123XYZ"``) or full ``instagram.com/p/...`` /
                ``instagram.com/reel/...`` URL.

        Returns:
            Dict[str, Any]: Detailed post or Reel metadata including caption,
                author, timestamp, play/like/comment counts, and media items,
                or an error dictionary.
        """
        target = code_or_url.strip()
        if not target:
            return {"error": "code_or_url is required."}
        payload: dict[str, Any]
        if target.startswith(("http://", "https://")):
            payload = {"url": target}
        else:
            payload = {"code": target}
        return self._post("/v1/instagram/post", payload)

    def get_instagram_comments(
        self,
        code_or_url: str,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        r"""Retrieve public comments on an Instagram post or Reel.

        Args:
            code_or_url (str): Instagram post/Reel shortcode, media ID, or
                full post/Reel URL.
            limit (int, optional): Maximum number of comments to return
                (1 to 50). (default: :obj:`20`)
            cursor (Optional[str], optional): Pagination cursor returned by a
                previous call. (default: :obj:`None`)

        Returns:
            Dict[str, Any]: Public comments and pagination metadata, or an
                error dictionary.
        """
        target = code_or_url.strip()
        if not target:
            return {"error": "code_or_url is required."}
        clamped_limit = max(1, min(int(limit), 50))
        payload: dict[str, Any] = {"limit": clamped_limit}
        if target.startswith(("http://", "https://")):
            payload["url"] = target
        else:
            payload["code"] = target
        if cursor:
            payload["cursor"] = cursor
        return self._post("/v1/instagram/comments", payload)

    def get_instagram_account_about(
        self,
        username: str,
    ) -> dict[str, Any]:
        r"""Retrieve public Instagram "About This Account" transparency data
        including account country/region and join date.

        Args:
            username (str): Instagram handle, numeric user ID, or profile URL.

        Returns:
            Dict[str, Any]: Account transparency fields such as country,
                date joined, and former username count, or an error
                dictionary.
        """
        target = self._clean_handle(username)
        if not target:
            return {"error": "username is required."}
        return self._post("/v1/instagram/about", {"username": target})

    def search_instagram_users(
        self,
        query: str,
        limit: int = 20,
    ) -> dict[str, Any]:
        r"""Search public Instagram user and creator accounts by keyword.

        Args:
            query (str): Keyword, niche, brand, or creator name to search.
            limit (int, optional): Maximum number of matching accounts to
                return (1 to 50). (default: :obj:`20`)

        Returns:
            Dict[str, Any]: Matching public Instagram accounts or an error
                dictionary.
        """
        cleaned_query = query.strip()
        if not cleaned_query:
            return {"error": "query is required."}
        clamped_limit = max(1, min(int(limit), 50))
        return self._post(
            "/v1/instagram/search/users",
            {"query": cleaned_query, "limit": clamped_limit},
        )

    def search_instagram_reels(
        self,
        query: str,
        limit: int = 20,
    ) -> dict[str, Any]:
        r"""Search public Instagram Reels by topic or keyword.

        Args:
            query (str): Topic, product, or trend keyword to search.
            limit (int, optional): Maximum number of Reels to return
                (1 to 50). (default: :obj:`20`)

        Returns:
            Dict[str, Any]: Matching public Instagram Reels or an error
                dictionary.
        """
        cleaned_query = query.strip()
        if not cleaned_query:
            return {"error": "query is required."}
        clamped_limit = max(1, min(int(limit), 50))
        return self._post(
            "/v1/instagram/search/reels",
            {"query": cleaned_query, "limit": clamped_limit},
        )

    def get_tools(self) -> list[FunctionTool]:
        r"""Returns a list of FunctionTool objects representing the
        functions in the toolkit.

        Returns:
            List[FunctionTool]: A list of FunctionTool objects.
        """
        return [
            FunctionTool(self.get_instagram_profile),
            FunctionTool(self.get_instagram_posts),
            FunctionTool(self.get_instagram_reels),
            FunctionTool(self.get_instagram_post_detail),
            FunctionTool(self.get_instagram_comments),
            FunctionTool(self.get_instagram_account_about),
            FunctionTool(self.search_instagram_users),
            FunctionTool(self.search_instagram_reels),
        ]
