"""Regression: transient DNS/connect failures must not fail a whole listing.

The original report was ``[Errno -3] Temporary failure in name resolution``
raised once by the Jira client and surfaced as a generic 502. Reads now retry a
few times, and exhausted network failures map to 503 instead of 502.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from pm_gateway.adapters.jira_http import JiraHttpAPIError, JiraHttpProvider
from pm_gateway.impl.provider_api import _is_network_error, _raise_provider_error


class _FakeSearch:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0
        self.kwargs: dict | None = None

    async def search_and_reconsile_issues_using_jql(self, **kwargs):
        self.calls += 1
        self.kwargs = kwargs
        if self.calls <= self.failures:
            raise httpx.ConnectError(
                "[Errno -3] Temporary failure in name resolution"
            )
        return SimpleNamespace(issues=[])


def _provider_with(search) -> JiraHttpProvider:
    provider = JiraHttpProvider(
        credential="user@example.com:token",
        base_url="https://rch-group.atlassian.net",
    )

    async def fake_ensure():
        return None, search, None, None

    provider._ensure = fake_ensure  # type: ignore[method-assign]
    return provider


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch):
    monkeypatch.setenv("PM_GATEWAY_PROVIDER_RETRY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("PM_GATEWAY_PROVIDER_ATTEMPTS", "3")


@pytest.mark.asyncio
async def test_list_work_items_retries_transient_dns_failure():
    search = _FakeSearch(failures=2)
    provider = _provider_with(search)

    items = await provider.list_work_items("rch-group", "RCHPAY")

    assert items == []
    assert search.calls == 3
    assert search.kwargs is not None
    assert search.kwargs["_request_timeout"] > 0


@pytest.mark.asyncio
async def test_list_work_items_gives_up_after_attempts():
    search = _FakeSearch(failures=99)
    provider = _provider_with(search)

    with pytest.raises(JiraHttpAPIError) as excinfo:
        await provider.list_work_items("rch-group", "RCHPAY")

    assert search.calls == 3
    assert excinfo.value.retryable is True
    assert excinfo.value.code == "connection_error"


def test_wrapped_transport_error_is_detected():
    cause = httpx.ConnectError("[Errno -3] Temporary failure in name resolution")
    wrapped = RuntimeError("wrapped by adapter")
    wrapped.__cause__ = cause

    assert _is_network_error(wrapped) is True


def test_retryable_marker_is_detected():
    assert _is_network_error(JiraHttpAPIError("boom", retryable=True)) is True


def test_provider_network_failure_maps_to_503():
    error = JiraHttpAPIError("boom", retryable=True)

    with pytest.raises(HTTPException) as excinfo:
        _raise_provider_error(error, "jira", "list_work_items")

    assert excinfo.value.status_code == 503


def test_provider_failure_still_maps_to_502():
    with pytest.raises(HTTPException) as excinfo:
        _raise_provider_error(RuntimeError("boom"), "jira", "list_work_items")

    assert excinfo.value.status_code == 502
