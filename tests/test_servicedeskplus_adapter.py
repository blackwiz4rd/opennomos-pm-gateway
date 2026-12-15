from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from pm_gateway.adapters.factory import (
    SUPPORTED_PROVIDERS,
    open_provider,
    validate_provider_context,
)
from pm_gateway.adapters.servicedeskplus import (
    ServiceDeskPlusAPIError,
    ServiceDeskPlusProvider,
)
from pm_gateway.impl import provider_api
from pm_gateway.security import validate_provider_base_url

TOKEN = "sdp-access-token"
JSON_CREDENTIAL = json.dumps(
    {
        "client_id": "cid",
        "client_secret": "csecret",
        "refresh_token": "rtoken",
        "region": "eu",
    }
)
API_BASE = "https://sdpondemand.manageengine.eu/app/itdesk/api/v3"


def _request_row(
    request_id: str = "1001",
    *,
    status: str = "Open",
    status_id: str = "10",
    subject: str = "Laptop will not boot",
) -> dict[str, Any]:
    return {
        "id": request_id,
        "display_id": f"SD-{request_id}",
        "subject": subject,
        "description": "<p>No display output.</p>",
        "status": {"id": status_id, "name": status},
        "priority": {"id": "2", "name": "High"},
        "urgency": {"id": "2", "name": "High"},
        "impact": {"id": "1", "name": "Affects Business"},
        "request_type": {"id": "1", "name": "Incident"},
        "category": {"id": "20", "name": "Hardware"},
        "subcategory": {"id": "21", "name": "Laptop"},
        "site": {"id": "30", "name": "HQ"},
        "department": {"id": "40", "name": "Engineering"},
        "group": {"id": "50", "name": "Service Desk"},
        "requester": {
            "id": "60",
            "name": "Ada Lovelace",
            "email_id": "ada@example.com",
        },
        "technician": {
            "id": "70",
            "name": "Grace Hopper",
            "email_id": "grace@example.com",
        },
        "created_time": {"value": "1767261600000", "display_value": "2026-01-01"},
        "last_updated_time": {"value": "1767348000000", "display_value": "2026-01-02"},
        "due_by_time": {"value": "1767520800000", "display_value": "2026-01-04"},
        "completed_time": None,
        "attachments": [
            {
                "file_id": "4001",
                "name": "screenshot.txt",
                "content_type": "text/plain",
                "size": "2048",
                "content_url": "https://sdpondemand.manageengine.eu/f/4001",
            }
        ],
    }


class FakeServiceDesk:
    def __init__(self) -> None:
        self.requests_log: list[httpx.Request] = []
        self.token_calls = 0
        self.requests: list[dict[str, Any]] = [_request_row()]
        self.notes: list[dict[str, Any]] = [
            {
                "id": "5001",
                "description": "<p>Looking into it.</p>",
                "added_by": {"id": "70", "name": "Grace Hopper"},
                "created_time": {"value": "1767265200000"},
                "last_updated_time": {"value": "1767265200000"},
            }
        ]
        self.page_size: int | None = None
        self.force_401_once = False
        self.fail_next: int | None = None
        self.created: dict[str, Any] | None = None
        self.last_update: dict[str, Any] | None = None
        self.last_note: dict[str, Any] | None = None

    def _input_data(self, request: httpx.Request) -> dict[str, Any]:
        if request.method == "GET":
            encoded = request.url.params.get("input_data")
        else:
            body = request.content.decode()
            params = httpx.QueryParams(body)
            encoded = params.get("input_data")
        return json.loads(encoded) if encoded else {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests_log.append(request)
        if request.url.path == "/oauth/v2/token":
            self.token_calls += 1
            assert request.url.host == "accounts.zoho.eu"
            return httpx.Response(
                200,
                json={"access_token": TOKEN, "expires_in": 3600, "token_type": "Bearer"},
            )
        assert request.headers["authorization"] == f"Zoho-oauthtoken {TOKEN}"
        assert request.headers["accept"] == "application/vnd.manageengine.sdp.v3+json"
        if self.force_401_once:
            self.force_401_once = False
            return httpx.Response(401, json={"response_status": {"status": "failed"}})
        if self.fail_next:
            status = self.fail_next
            self.fail_next = None
            return httpx.Response(
                status,
                json={
                    "response_status": {
                        "status": "failed",
                        "status_code": 4000,
                        "messages": [{"message": "Status transition requires resolution"}],
                    }
                },
            )
        data = self._input_data(request)
        path = request.url.path
        if path.endswith("/api/v3/requests") and request.method == "GET":
            list_info = data.get("list_info", {})
            start = int(list_info.get("start_index", 1))
            row_count = int(list_info.get("row_count", 100))
            size = self.page_size or row_count
            rows = self.requests[start - 1 : start - 1 + size]
            has_more = start - 1 + size < len(self.requests)
            return httpx.Response(
                200,
                json={
                    "response_status": [{"status": "success", "status_code": 2000}],
                    "list_info": {"has_more_rows": has_more, "start_index": start},
                    "requests": rows,
                },
            )
        if path.endswith("/api/v3/requests") and request.method == "POST":
            payload = data["request"]
            self.created = payload
            new = {
                **_request_row("2001", subject=payload["subject"]),
                "description": payload.get("description"),
            }
            self.requests.append(new)
            return httpx.Response(
                200,
                json={
                    "response_status": [{"status": "success", "status_code": 2000}],
                    "request": new,
                },
            )
        if "/notes" in path and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "response_status": [{"status": "success", "status_code": 2000}],
                    "list_info": {"has_more_rows": False, "start_index": 1},
                    "notes": self.notes,
                },
            )
        if "/notes" in path and request.method == "POST":
            payload = data["request_note"]
            self.last_note = payload
            return httpx.Response(
                200,
                json={
                    "response_status": [{"status": "success", "status_code": 2000}],
                    "request_note": {
                        "id": "5002",
                        "description": payload["description"],
                    },
                },
            )
        parts = path.split("/api/v3/requests/")
        if len(parts) == 2 and "/notes" not in parts[1]:
            request_id = parts[1]
            if request.method == "PUT":
                self.last_update = data["request"]
                for row in self.requests:
                    if row["id"] == request_id:
                        status = data["request"].get("status", {})
                        row["status"] = {
                            "id": status.get("id", "11"),
                            "name": status.get("name", "In Progress"),
                        }
                        return httpx.Response(
                            200,
                            json={
                                "response_status": [{"status": "success", "status_code": 2000}],
                                "request": row,
                            },
                        )
                return httpx.Response(404, json={"response_status": {"status": "failed"}})
            for row in self.requests:
                if row["id"] == request_id:
                    return httpx.Response(
                        200,
                        json={
                            "response_status": [{"status": "success", "status_code": 2000}],
                            "request": row,
                        },
                    )
            return httpx.Response(
                404,
                json={
                    "response_status": {
                        "status": "failed",
                        "status_code": 4004,
                        "messages": [{"message": "Request not found"}],
                    }
                },
            )
        return httpx.Response(404, json={})


@pytest.fixture
def fake() -> FakeServiceDesk:
    return FakeServiceDesk()


@pytest.fixture
def adapter(fake: FakeServiceDesk) -> ServiceDeskPlusProvider:
    return ServiceDeskPlusProvider(
        JSON_CREDENTIAL, transport=httpx.MockTransport(fake)
    )


def test_provider_is_registered() -> None:
    assert "servicedeskplus" in SUPPORTED_PROVIDERS
    validate_provider_context("servicedeskplus", TOKEN, None)
    validate_provider_base_url("servicedeskplus", API_BASE)
    with pytest.raises(ValueError, match="not allowlisted"):
        validate_provider_base_url(
            "servicedeskplus", "https://attacker.example/app/itdesk/api/v3"
        )


@pytest.mark.asyncio
async def test_open_provider_returns_adapter() -> None:
    async with open_provider("servicedeskplus", TOKEN, API_BASE) as opened:
        assert isinstance(opened, ServiceDeskPlusProvider)
        assert opened.base_url == API_BASE


def test_credential_and_base_url_shapes() -> None:
    from pm_gateway.adapters.servicedeskplus import _parse_credential

    parsed = _parse_credential(
        "zoho:cid:csecret:rtoken"
    )
    assert parsed["client_id"] == "cid"
    assert parsed["refresh_token"] == "rtoken"
    assert _parse_credential("access_token:abc")["access_token"] == "abc"
    assert _parse_credential("abc")["access_token"] == "abc"
    with pytest.raises(ValueError, match="refresh_token"):
        _parse_credential('{"client_id": "cid"}')
    with pytest.raises(ValueError, match="region"):
        _parse_credential('{"access_token": "a", "region": "mars"}')

    provider = ServiceDeskPlusProvider(TOKEN)
    assert provider.base_url == "https://sdpondemand.manageengine.com/app/itdesk/api/v3"
    provider = ServiceDeskPlusProvider(
        TOKEN, "https://sdpondemand.manageengine.com/app/custom"
    )
    assert provider.base_url.endswith("/app/custom/api/v3")
    provider = ServiceDeskPlusProvider(
        TOKEN, "https://sdpondemand.manageengine.com/app/itdesk/api/v3"
    )
    assert provider.base_url == API_BASE.replace(".eu", ".com").replace(
        "/api/v3", "/api/v3"
    ) or provider.base_url.endswith("/api/v3")


@pytest.mark.asyncio
async def test_list_work_items_paginates_and_maps(adapter, fake, monkeypatch) -> None:
    fake.requests = [
        _request_row("1001"),
        _request_row("1002", subject="Printer jam"),
        _request_row("1003", subject="VPN down"),
    ]
    fake.page_size = 2
    items = await adapter.list_work_items("itdesk", "requests")
    assert [item["id"] for item in items] == ["1001", "1002", "1003"]
    assert fake.token_calls == 1

    item = items[0]
    assert item["identifier"] == "SD-1001"
    assert item["title"] == "Laptop will not boot"
    assert item["state"] == "Open"
    assert item["state_id"] == "10"
    assert item["state_category"] == "unstarted"
    assert item["priority"] == "High"
    assert item["priority_value"] == 2
    assert item["creator"] == "Ada Lovelace"
    assert item["assignee"] == "Grace Hopper"
    assert item["team_name"] == "Engineering"
    assert item["components"] == ["Hardware", "Laptop"]
    assert item["custom_fields"]["site"] == "HQ"
    assert item["created_at"] == "2026-01-01T10:00:00+00:00"
    assert item["due_date"] == "2026-01-04"
    assert item["provider"] == "servicedeskplus"

    list_requests = [
        r for r in fake.requests_log if r.url.path.endswith("/api/v3/requests")
    ]
    data = fake._input_data(list_requests[0])
    assert data["list_info"]["start_index"] == 1
    assert data["list_info"]["row_count"] == 100


@pytest.mark.asyncio
async def test_token_is_refreshed_once_on_401(adapter, fake) -> None:
    fake.force_401_once = True
    item = await adapter.get_work_item("itdesk", "requests", "1001")
    assert item["id"] == "1001"
    assert fake.token_calls == 2
    # Cached for the next call.
    await adapter.get_work_item("itdesk", "requests", "1001")
    assert fake.token_calls == 2


@pytest.mark.asyncio
async def test_not_found_maps_to_api_error(adapter) -> None:
    with pytest.raises(ServiceDeskPlusAPIError) as exc:
        await adapter.get_work_item("itdesk", "requests", "9999")
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_update_maps_status_and_fields(adapter, fake) -> None:
    updated = await adapter.update_work_item(
        "itdesk",
        "requests",
        "1001",
        {"state": "In Progress", "title": "New subject", "priority": "Medium"},
    )
    assert fake.last_update == {
        "status": {"name": "In Progress"},
        "subject": "New subject",
        "priority": {"name": "Medium"},
    }
    assert updated["state"] == "In Progress"


@pytest.mark.asyncio
async def test_create_work_item_posts_request(adapter, fake) -> None:
    created = await adapter.create_work_item(
        "itdesk",
        "requests",
        {
            "title": "Need a monitor",
            "description": "<p>External display</p>",
            "priority": "High",
            "requester_email": "lincoln@example.com",
            "category": "Hardware",
            "due_date": "2026-01-05",
        },
    )
    assert fake.created["subject"] == "Need a monitor"
    assert fake.created["priority"] == {"name": "High"}
    assert fake.created["requester"] == {"email_id": "lincoln@example.com"}
    assert fake.created["category"] == {"name": "Hardware"}
    assert fake.created["due_by_time"] == {"value": "1767571200000"}
    assert created["id"] == "2001"
    with pytest.raises(ValueError, match="subject"):
        await adapter.create_work_item("itdesk", "requests", {"title": " "})


@pytest.mark.asyncio
async def test_comments_attachments_and_add_comment(adapter, fake) -> None:
    comments = await adapter.list_comments("itdesk", "requests", "1001")
    assert comments[0]["body"] == "<p>Looking into it.</p>"
    assert comments[0]["author"]["display_name"] == "Grace Hopper"
    assert comments[0]["created_at"] == "2026-01-01T11:00:00+00:00"

    created = await adapter.add_comment(
        "itdesk", "requests", "1001", "Fixed", show_to_requester=True
    )
    assert fake.last_note["description"] == "Fixed"
    assert fake.last_note["show_to_requester"] is True
    assert created["id"] == "5002"

    attachments = await adapter.list_attachments("itdesk", "requests", "1001")
    assert attachments == [
        {
            "id": "4001",
            "name": "screenshot.txt",
            "media_type": "text/plain",
            "size_bytes": 2048,
            "url": "https://sdpondemand.manageengine.eu/f/4001",
            "created_at": None,
        }
    ]


@pytest.mark.asyncio
async def test_list_states_uses_observed_statuses(adapter, fake) -> None:
    fake.requests = [
        _request_row("1001", status="Open", status_id="10"),
        _request_row("1002", status="In Progress", status_id="11"),
    ]
    states = await adapter.list_states("itdesk", "requests")
    assert {s["name"]: s["group"] for s in states} == {
        "Open": "unstarted",
        "In Progress": "started",
    }


@pytest.mark.asyncio
async def test_error_body_is_not_exposed_by_default(adapter, fake) -> None:
    fake.fail_next = 400
    with pytest.raises(ServiceDeskPlusAPIError) as exc:
        await adapter.get_work_item("itdesk", "requests", "1001")
    assert "resolution" not in str(exc.value)


@pytest.mark.asyncio
async def test_capabilities_and_dispatch(monkeypatch) -> None:
    capabilities = await provider_api._dispatch(
        "get_capabilities", {}, "servicedeskplus", TOKEN, None
    )
    features = {feature.name: feature.supported for feature in capabilities.features}
    assert capabilities.provider.product_name == "ManageEngine ServiceDesk Plus Cloud"
    assert features["work-items.read"] is True
    assert features["work-items.transition"] is True
    assert features["comments.read"] is True
    assert features["attachments.read"] is True
    assert features["custom-fields.discovery"] is True
    assert features["boards.list"] is False
    assert features["iterations.list"] is False


@pytest.mark.asyncio
async def test_dispatch_lists_and_transitions(monkeypatch, fake) -> None:
    provider = ServiceDeskPlusProvider(TOKEN, transport=httpx.MockTransport(fake))

    @asynccontextmanager
    async def fake_open_provider(name, credential, base_url, *, mode=None):
        assert name == "servicedeskplus"
        yield provider

    monkeypatch.setattr(provider_api, "open_provider", fake_open_provider)
    page = await provider_api._dispatch(
        "list_work_items",
        {"workspaceId": "itdesk", "containerId": "requests"},
        "servicedeskplus",
        TOKEN,
        None,
    )
    assert page.items[0].title == "Laptop will not boot"
    assert page.items[0].source.resource_type == "request"

    class Transition:
        target_state_id = None
        target_state_name = "In Progress"

    transitioned = await provider_api._dispatch(
        "transition_work_item",
        {
            "workspaceId": "itdesk",
            "containerId": "requests",
            "workItemId": "1001",
            "transition_request": Transition(),
        },
        "servicedeskplus",
        TOKEN,
        None,
    )
    assert transitioned.status.name == "In Progress"
