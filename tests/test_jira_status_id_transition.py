"""Regression: a global Jira status id must resolve to a valid issue transition.

Column state mappings store the status id returned by ``list_states`` (e.g.
``"3"``). Issue transitions expose a per-workflow ``to`` object whose id often
differs, so the adapter must also resolve the status name and match on that.
"""

from __future__ import annotations

import pytest

from pm_gateway.adapters.jira_http import JiraHttpProvider


class _FakeIssuesApi:
    def __init__(self) -> None:
        self.transitioned: list[str] = []

    async def get_transitions(self, issue_id_or_key: str, **kwargs):
        # The only transition goes to status id "99" (not the global status id
        # "3"), but its name is "In Progress" — matching the resolved status.
        return {
            "transitions": [
                {
                    "id": "51",
                    "name": "Start Progress",
                    "to": {"id": "99", "name": "In Progress"},
                }
            ]
        }

    async def do_transition(self, issue_id_or_key: str, issue_update_details, **kwargs) -> None:
        transition = issue_update_details.transition
        transition_id = (
            transition.get("id") if isinstance(transition, dict) else transition.id
        )
        self.transitioned.append(str(transition_id))


@pytest.mark.asyncio
async def test_status_id_resolves_via_state_name(monkeypatch):
    provider = JiraHttpProvider(
        credential="user@example.com:token", base_url="https://jira.example.com"
    )
    issues = _FakeIssuesApi()

    async def fake_list_states(workspace_slug, project_id):
        return [{"id": "3", "name": "In Progress"}]

    async def fake_ensure():
        return None, None, issues, None

    async def fake_get_work_item(workspace_slug, project_id, work_item_id):
        return {"id": work_item_id}

    monkeypatch.setattr(provider, "list_states", fake_list_states)
    monkeypatch.setattr(provider, "_ensure", fake_ensure)
    monkeypatch.setattr(provider, "get_work_item", fake_get_work_item)

    await provider.update_work_item("ws", "proj", "RCHPAY-3638", {"state": "3"})

    assert issues.transitioned == ["51"]


@pytest.mark.asyncio
async def test_already_in_target_state_is_noop(monkeypatch):
    """After a restart the issue may already be in the target state; Jira
    exposes no transition to it, so the adapter must not raise."""
    provider = JiraHttpProvider(
        credential="user@example.com:token", base_url="https://jira.example.com"
    )
    issues = _FakeIssuesApi()

    async def fake_list_states(workspace_slug, project_id):
        return [{"id": "3", "name": "In Progress"}]

    async def fake_ensure():
        return None, None, issues, None

    async def fake_get_work_item(workspace_slug, project_id, work_item_id):
        return {"id": work_item_id, "state_id": "3", "state": "In Progress"}

    monkeypatch.setattr(provider, "list_states", fake_list_states)
    monkeypatch.setattr(provider, "_ensure", fake_ensure)
    monkeypatch.setattr(provider, "get_work_item", fake_get_work_item)

    result = await provider.update_work_item("ws", "proj", "RCHPAY-2976", {"state": "3"})

    assert issues.transitioned == []
    assert result["state_id"] == "3"
