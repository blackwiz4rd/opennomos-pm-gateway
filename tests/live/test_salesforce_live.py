"""Live Salesforce Service Cloud compatibility checks.

Read-only. Enable with ``SALESFORCE_LIVE=1``, ``SALESFORCE_INSTANCE_URL`` (for
example ``https://acme.my.salesforce.com``) and ``SALESFORCE_CREDENTIAL``. The
credential accepts an access token, ``client_credentials:<id>:<secret>`` or
``jwt:<consumer_key>:<username>:<private_key>``; ``SALESFORCE_ACCESS_TOKEN`` is
still honoured for the token-only form. Point ``SALESFORCE_TEST_CONTAINER`` at a
container to inspect it instead of ``cases``.
"""

from __future__ import annotations

import contextlib
import os

import pytest

from pm_gateway.adapters.salesforce import SalesforceProvider
from pm_gateway.adapters.serialization import as_work_item

TOKEN = os.getenv("SALESFORCE_CREDENTIAL", "").strip() or os.getenv(
    "SALESFORCE_ACCESS_TOKEN", ""
).strip()
BASE_URL = os.getenv("SALESFORCE_INSTANCE_URL", "").strip() or None
LIVE_ENABLED = os.getenv("SALESFORCE_LIVE", "").strip().lower() in {"1", "true", "yes", "on"}
CONTAINER = os.getenv("SALESFORCE_TEST_CONTAINER", "cases").strip() or "cases"

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not (TOKEN and BASE_URL and LIVE_ENABLED),
        reason="live Salesforce checks need SALESFORCE_LIVE=1, SALESFORCE_CREDENTIAL and SALESFORCE_INSTANCE_URL",
    ),
]


@contextlib.asynccontextmanager
async def _provider(credential: str | None = None):
    provider = SalesforceProvider(credential or TOKEN, BASE_URL)
    try:
        yield provider
    finally:
        await provider.invalidate()


async def test_containers_are_listable(check) -> None:
    with check("containers.list") as entry:
        async with _provider() as provider:
            containers = await provider.list_projects("org")
        assert containers, "Salesforce returned no containers"
        assert any(container["id"] == "cases" for container in containers)
        entry["detail"] = f"{len(containers)} containers"


async def test_workflow_states_are_listable(check) -> None:
    with check("workflow-states.list") as entry:
        async with _provider() as provider:
            states = await provider.list_states("org", CONTAINER)
        assert isinstance(states, list)
        entry["detail"] = f"{len(states)} states"


async def test_work_items_are_normalized(check) -> None:
    with check("work-items.read + normalization") as entry:
        async with _provider() as provider:
            items = await provider.list_work_items("org", CONTAINER)
            if not items:
                entry["detail"] = "container is empty"
                return
            item = items[0]
            assert item["id"]
            assert item["provider"] == "salesforce"
            projected = as_work_item(
                item,
                provider="salesforce",
                workspace_id="org",
                container_id=CONTAINER,
                base_url=BASE_URL,
            ).to_dict()
            assert projected["source"]["provider"] == "salesforce"
        entry["detail"] = f"{len(items)} items"


async def test_single_work_item_round_trips(check) -> None:
    with check("work-items.read (single item)") as entry:
        async with _provider() as provider:
            items = await provider.list_work_items("org", CONTAINER)
            if not items:
                entry["detail"] = "container is empty"
                return
            fetched = await provider.get_work_item("org", CONTAINER, items[0]["id"])
            assert fetched["id"] == items[0]["id"]
        entry["detail"] = "passed"


async def test_comments_and_attachments_are_readable(check) -> None:
    with check("comments.read + attachments.read") as entry:
        async with _provider() as provider:
            items = await provider.list_work_items("org", CONTAINER)
            if not items:
                entry["detail"] = "container is empty"
                return
            comments = await provider.list_comments("org", CONTAINER, items[0]["id"])
            attachments = await provider.list_attachments("org", CONTAINER, items[0]["id"])
            assert isinstance(comments, list)
            assert isinstance(attachments, list)
        entry["detail"] = f"{len(comments)} comments, {len(attachments)} attachments"


async def test_invalid_token_errors_are_sanitized(check) -> None:
    with check("auth failure handling") as entry:
        invalid = "pm-gateway-invalid-live-test-token"
        async with _provider(invalid) as provider:
            with pytest.raises(Exception) as exc:
                await provider.list_work_items("org", CONTAINER)
            assert invalid not in str(exc.value)
        entry["detail"] = "passed"
