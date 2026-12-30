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
from unittest.mock import patch

import httpx
import pytest

from camel.toolkits import GradesToolkit

KEY = "test-key-123"
BIZ = "11111111-1111-4111-8111-111111111111"
REV = "22222222-2222-4222-8222-222222222222"
BASE = "https://app.grades.com/api/v1"


def _response(status=200, data=None, headers=None, text=None):
    request = httpx.Request("GET", BASE)
    if text is not None:
        return httpx.Response(
            status, text=text, headers=headers, request=request
        )
    return httpx.Response(status, json=data, headers=headers, request=request)


@pytest.fixture
def http():
    with patch("camel.toolkits.grades_toolkit.httpx.request") as request:
        request.return_value = _response(200, {"data": []})
        yield request


@pytest.fixture
def toolkit():
    return GradesToolkit(api_key=KEY)


def test_missing_key_raises(monkeypatch):
    monkeypatch.delenv("GRADES_API_KEY", raising=False)
    with pytest.raises(ValueError):
        GradesToolkit()


def test_key_from_env(monkeypatch, http):
    monkeypatch.setenv("GRADES_API_KEY", "env-key")
    GradesToolkit().grades_list_businesses()
    headers = http.call_args.kwargs["headers"]
    assert headers["Authorization"] == "Bearer env-key"


def test_key_never_in_repr(toolkit):
    assert KEY not in repr(toolkit)


def test_get_tools(toolkit):
    names = [tool.get_function_name() for tool in toolkit.get_tools()]
    assert names == [
        "grades_list_businesses",
        "grades_search_reviews",
        "grades_review_summary",
        "grades_draft_reply",
        "grades_send_review_request",
    ]
    schema = toolkit.get_tools()[1].get_openai_tool_schema()
    assert "company" in schema["function"]["parameters"]["properties"]


def test_get_tools_read_only():
    names = [
        tool.get_function_name()
        for tool in GradesToolkit(api_key=KEY, read_only=True).get_tools()
    ]
    assert names == [
        "grades_list_businesses",
        "grades_search_reviews",
        "grades_review_summary",
    ]


def test_send_review_request_description_warns(toolkit):
    tool = toolkit.get_tools()[4]
    schema = tool.get_openai_tool_schema()
    description = " ".join(schema["function"]["description"].split())
    assert "real email" in description
    assert "explicitly asked" in description


def test_list_businesses(toolkit, http):
    http.return_value = _response(
        200,
        {
            "data": [
                {
                    "uuid": BIZ,
                    "name": "Acme Dental",
                    "location_nickname": "Downtown",
                    "address": {"city": "Austin"},
                    "website": "https://acme.example",
                }
            ]
        },
    )
    result = toolkit.grades_list_businesses()
    assert result == {
        "businesses": [
            {
                "id": BIZ,
                "name": "Acme Dental",
                "location": "Downtown",
                "city": "Austin",
                "website": "https://acme.example",
            }
        ],
        "count": 1,
    }
    args, kwargs = http.call_args
    assert args == ("GET", f"{BASE}/companies")
    assert kwargs["headers"]["Authorization"] == f"Bearer {KEY}"
    assert kwargs["follow_redirects"] is False
    assert kwargs["timeout"] == 60.0


def test_search_reviews_params_and_mapping(toolkit, http):
    http.return_value = _response(
        200,
        {
            "data": [
                {
                    "uuid": REV,
                    "source_name": "Google",
                    "rating": 2,
                    "author": "Ann",
                    "text": "Slow service",
                    "published_at": "2026-12-01T10:00:00Z",
                    "external_url": "https://g.example/r",
                    "response_text": None,
                    "needs_reply": True,
                }
            ],
            "meta": {"next_cursor": "abc"},
        },
    )
    result = toolkit.grades_search_reviews(
        company=BIZ,
        query=" slow ",
        needs_reply=True,
        max_rating=3,
        published_from="2026-11-01",
        limit=10,
    )
    assert result["count"] == 1
    assert result["next_cursor"] == "abc"
    assert result["reviews"][0]["site"] == "Google"
    assert result["reviews"][0]["needs_reply"] is True
    args, kwargs = http.call_args
    assert args == ("GET", f"{BASE}/companies/{BIZ}/reviews")
    assert kwargs["params"] == {
        "s": "slow",
        "max_rating": 3,
        "published_from": "2026-11-01",
        "limit": 10,
        "needs_reply": "true",
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"company": "not-a-uuid"},
        {"company": BIZ, "min_rating": 6},
        {"company": BIZ, "published_to": "12/01/2026"},
        {"company": BIZ, "limit": 500},
    ],
)
def test_search_reviews_rejects_bad_input(toolkit, http, kwargs):
    result = toolkit.grades_search_reviews(**kwargs)
    assert set(result) == {"error"}
    http.assert_not_called()


def test_review_summary(toolkit, http):
    http.return_value = _response(
        200, {"data": {"total": 12, "average_rating": 4.5}}
    )
    result = toolkit.grades_review_summary(BIZ, "2026-11-01", "2026-11-30")
    assert result == {"total": 12, "average_rating": 4.5}
    args, kwargs = http.call_args
    assert args == ("GET", f"{BASE}/companies/{BIZ}/stats/period")
    assert kwargs["params"] == {"from": "2026-11-01", "to": "2026-11-30"}


def test_review_summary_dates_in_order(toolkit, http):
    result = toolkit.grades_review_summary(BIZ, "2026-12-01", "2026-11-01")
    assert "error" in result
    http.assert_not_called()


def test_draft_reply_posts_nothing_else(toolkit, http):
    http.return_value = _response(
        200,
        {
            "data": {
                "draft": "Thank you, Ann.",
                "needs_review": False,
                "remaining_this_month": 99,
            }
        },
    )
    result = toolkit.grades_draft_reply(BIZ, REV, "Mention the new hours")
    assert result == {
        "draft": "Thank you, Ann.",
        "needs_review": False,
        "remaining_this_month": 99,
    }
    args, kwargs = http.call_args
    assert args == (
        "POST",
        f"{BASE}/companies/{BIZ}/reviews/{REV}/reply-draft",
    )
    assert kwargs["json"] == {"instructions": "Mention the new hours"}
    assert http.call_count == 1


def test_draft_reply_not_ready(toolkit, http):
    http.return_value = _response(200, {"data": {"draft": ""}})
    assert "error" in toolkit.grades_draft_reply(BIZ, REV)


def test_send_review_request_email_only(toolkit, http):
    http.return_value = _response(
        201,
        {
            "data": {"id": "rr_1", "status": "queued"},
            "meta": {"existing": False},
        },
    )
    result = toolkit.grades_send_review_request(
        BIZ, "ann@example.com", name="Ann", external_ref="job-7"
    )
    assert result == {
        "request_id": "rr_1",
        "status": "queued",
        "existing": False,
        "note": None,
    }
    args, kwargs = http.call_args
    assert args == ("POST", f"{BASE}/companies/{BIZ}/review-requests")
    assert kwargs["json"] == {
        "contact": {"email": "ann@example.com", "name": "Ann"},
        "channels": ["email"],
        "external_ref": "job-7",
    }


def test_send_review_request_bad_email(toolkit, http):
    result = toolkit.grades_send_review_request(BIZ, "not an email")
    assert set(result) == {"error"}
    http.assert_not_called()


def test_api_error_message(toolkit, http):
    http.return_value = _response(404, {"detail": "Business not found."})
    result = toolkit.grades_list_businesses()
    assert result == {"error": "Business not found. (Grades.com, error 404)"}


def test_rate_limit_message(toolkit, http):
    http.return_value = _response(429, {}, headers={"Retry-After": "30"})
    result = toolkit.grades_list_businesses()
    assert "Try again in 30 seconds" in result["error"]


def test_non_json_answer(toolkit, http):
    http.return_value = _response(200, text="<html>")
    assert "could not read" in toolkit.grades_list_businesses()["error"]


def test_timeout_and_network_errors(toolkit, http):
    http.side_effect = httpx.ReadTimeout("slow")
    assert "too long" in toolkit.grades_list_businesses()["error"]
    http.side_effect = httpx.ConnectError("down")
    assert "Could not reach" in toolkit.grades_list_businesses()["error"]


def test_key_never_in_errors(toolkit, http):
    http.return_value = _response(401, {"detail": "Unauthenticated."})
    result = toolkit.grades_list_businesses()
    assert KEY not in str(result)
    http.side_effect = httpx.ConnectError(f"failed with {KEY}")
    assert KEY not in str(toolkit.grades_list_businesses())
