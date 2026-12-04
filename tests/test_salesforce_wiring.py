from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException

from pm_gateway.adapters.factory import (
    SUPPORTED_PROVIDERS,
    open_provider,
    validate_provider_context,
)
from pm_gateway.adapters.salesforce import SalesforceProvider
from pm_gateway.impl import provider_api
from pm_gateway.security import (
    validate_native_identifiers,
    validate_provider_base_url,
)

TOKEN = "salesforce-access-token"
INSTANCE = "https://acme.my.salesforce.com"


def test_provider_is_registered() -> None:
    assert "salesforce" in SUPPORTED_PROVIDERS
    validate_provider_context("salesforce", TOKEN, INSTANCE)


@pytest.mark.asyncio
async def test_open_provider_returns_salesforce_adapter() -> None:
    async with open_provider("salesforce", TOKEN, INSTANCE) as adapter:
        assert isinstance(adapter, SalesforceProvider)


def test_instance_url_is_required_by_the_allowlist() -> None:
    with pytest.raises(ValueError):
        validate_provider_base_url("salesforce", None)


def test_salesforce_hosts_are_allowlisted() -> None:
    assert validate_provider_base_url("salesforce", INSTANCE) == INSTANCE
    assert (
        validate_provider_base_url(
            "salesforce", "https://acme.sandbox.my.salesforce.com"
        )
        == "https://acme.sandbox.my.salesforce.com"
    )
    with pytest.raises(ValueError):
        validate_provider_base_url("salesforce", "https://salesforce.example.invalid")


def test_container_identifiers_are_validated() -> None:
    validate_native_identifiers(
        "salesforce",
        {"containerId": "case-record-type:Support", "workItemId": "500000000000001AAA"},
    )
    for container in ("../../etc/passwd", "cases; DROP TABLE", "knowledge:en US"):
        with pytest.raises(ValueError):
            validate_native_identifiers("salesforce", {"containerId": container})


@pytest.mark.asyncio
async def test_capabilities_expose_comments_and_attachments() -> None:
    capabilities = await provider_api._dispatch(
        "get_capabilities", {}, "salesforce", TOKEN, INSTANCE
    )
    features = {feature.name: feature.supported for feature in capabilities.features}

    assert capabilities.provider.product_name == "Salesforce Service Cloud"
    assert features["comments.read"] is True
    assert features["attachments.read"] is True
    assert features["work-items.transition"] is True
    assert features["boards.list"] is False
    assert features["iterations.list"] is False


@pytest.mark.asyncio
async def test_comments_are_mapped_onto_the_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeAdapter:
        async def list_comments(self, workspace, container, work_item):
            assert (workspace, container, work_item) == (
                "acme",
                "cases",
                "500000000000001AAA",
            )
            return [
                {
                    "id": "00a000000000001AAA",
                    "body": "Looking into it.",
                    "author": {
                        "id": "005000000000001AAA",
                        "display_name": "Ada Lovelace",
                    },
                    "created_at": "2026-01-01T12:00:00.000+0000",
                    "updated_at": None,
                }
            ]

    @asynccontextmanager
    async def fake_open_provider(provider, credential, base_url, *, mode=None):
        assert provider == "salesforce"
        yield FakeAdapter()

    monkeypatch.setattr(provider_api, "open_provider", fake_open_provider)

    page = await provider_api._dispatch(
        "list_work_item_comments",
        {
            "workspaceId": "acme",
            "containerId": "cases",
            "workItemId": "500000000000001AAA",
        },
        "salesforce",
        TOKEN,
        INSTANCE,
    )

    assert page.items[0].body == "Looking into it."
    assert page.items[0].author.display_name == "Ada Lovelace"


@pytest.mark.asyncio
async def test_attachments_are_mapped_onto_the_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeAdapter:
        async def list_attachments(self, workspace, container, work_item):
            return [
                {
                    "id": "069000000000001AAA",
                    "name": "screenshot.png",
                    "media_type": "PNG",
                    "size_bytes": 2048,
                    "url": "https://acme.my.salesforce.com/services/data/v64.0/sobjects/ContentVersion/068000000000001AAA/VersionData",
                    "created_at": "2026-01-02T00:00:00.000+0000",
                }
            ]

    @asynccontextmanager
    async def fake_open_provider(provider, credential, base_url, *, mode=None):
        yield FakeAdapter()

    monkeypatch.setattr(provider_api, "open_provider", fake_open_provider)

    page = await provider_api._dispatch(
        "list_work_item_attachments",
        {
            "workspaceId": "acme",
            "containerId": "cases",
            "workItemId": "500000000000001AAA",
        },
        "salesforce",
        TOKEN,
        INSTANCE,
    )

    assert page.items[0].name == "screenshot.png"
    assert page.items[0].size_bytes == 2048


@pytest.mark.asyncio
async def test_list_work_items_dispatch_uses_the_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeAdapter:
        async def list_work_items(self, workspace, container, **kwargs):
            return [
                {
                    "id": "500000000000001AAA",
                    "identifier": "00001042",
                    "title": "Ship the Salesforce adapter",
                    "state": "In Progress",
                    "state_id": "In Progress",
                    "state_category": "started",
                    "provider": "salesforce",
                    "item_type": "case",
                    "url": f"{INSTANCE}/lightning/r/Case/500000000000001AAA/view",
                }
            ]

    @asynccontextmanager
    async def fake_open_provider(provider, credential, base_url, *, mode=None):
        yield FakeAdapter()

    monkeypatch.setattr(provider_api, "open_provider", fake_open_provider)

    page = await provider_api._dispatch(
        "list_work_items",
        {"workspaceId": "acme", "containerId": "cases"},
        "salesforce",
        TOKEN,
        INSTANCE,
    )

    assert page.items[0].title == "Ship the Salesforce adapter"
    assert page.items[0].status.category == "started"
    assert page.items[0].source.resource_type == "case"


@pytest.mark.asyncio
async def test_providers_without_comment_support_still_return_501(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeAdapter:
        pass

    @asynccontextmanager
    async def fake_open_provider(provider, credential, base_url, *, mode=None):
        yield FakeAdapter()

    monkeypatch.setattr(provider_api, "open_provider", fake_open_provider)

    with pytest.raises(HTTPException) as exc:
        await provider_api._dispatch(
            "list_work_item_comments",
            {
                "workspaceId": "acme",
                "containerId": "cases",
                "workItemId": "500000000000001AAA",
            },
            "salesforce",
            TOKEN,
            INSTANCE,
        )
    assert exc.value.status_code == 501
