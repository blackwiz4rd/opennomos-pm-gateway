"""Tests for the canonical survey aggregates (mirrored in public-site TypeScript)."""

from pm_gateway.insights import compute_stats


def item(
    identifier: str,
    *,
    item_type: str = "Bug",
    state: str = "Done",
    created: str = "2026-01-01T10:00:00Z",
    completed: str | None = "2026-01-04T10:00:00Z",
    provider: str = "jira",
) -> dict:
    return {
        "id": identifier,
        "identifier": identifier,
        "title": f"Item {identifier}",
        "status": {"name": state, "category": "completed" if completed else "started"},
        "itemType": {"name": item_type},
        "dates": {"createdAt": created, "completedAt": completed},
        "source": {"provider": provider, "resourceType": "issue"},
    }


def test_compute_stats_counts_bugs_and_cycle_time() -> None:
    stats = compute_stats([item("A-1"), item("A-2", completed=None, state="In Progress")])
    assert stats["itemCount"] == 2
    assert stats["bugCount"] == 2
    assert stats["completedCount"] == 1
    assert stats["medianCycleDays"] == 3.0
    assert stats["cycleBucket"] == "d3_7"
    assert stats["providers"] == ["jira"]
    assert stats["bugsPerMonth"] == 2.0
    assert stats["stateCounts"] == {"Done": 1, "In Progress": 1}
    assert stats["itemTypes"] == ["Bug"]
    assert stats["lowConfidence"] is True


def test_compute_stats_infers_missing_category_from_state_name() -> None:
    record = item("A-3")
    record["status"] = {"name": "Closed"}
    stats = compute_stats([record])
    assert stats["completedCount"] == 1


def test_compute_stats_parses_jira_csv_locale_dates() -> None:
    record = item("RCH-1", created="10/12/2026 04:10:49", completed="14/12/2026 04:10:49")
    stats = compute_stats([record])
    assert stats["firstDate"] == "2026-12-10T04:10:49+00:00"
    assert stats["medianCycleDays"] == 4.0
    assert stats["p75CycleDays"] == 4.0
    assert stats["cycleBuckets"]["d3_7"] == 1
    assert stats["bugShare"] == 100.0
    assert stats["doneRate"] == 100.0


def test_discarded_items_are_not_counted_as_fixes() -> None:
    discarded = item("A-4", state="Discarded")
    discarded["status"] = {"name": "Discarded", "category": "completed"}
    stats = compute_stats([item("A-1"), discarded])
    assert stats["cancelledCount"] == 1
    assert stats["completedCount"] == 1
    assert stats["cycleBucket"] == "d3_7"
    assert stats["medianCycleDays"] == 3.0


def test_compute_stats_extended_breakdowns() -> None:
    closed = item("A-1", created="2026-01-10T10:00:00Z", completed="2026-01-17T10:00:00Z")
    closed["priority"] = {"nativeValue": "High"}
    closed["assignees"] = [{"displayName": "Anna"}]
    closed["creator"] = {"displayName": "Luca"}
    closed["memberships"] = [{"name": "Project X"}]
    open_item = item("A-2", created="2026-01-20T10:00:00Z", completed=None, state="In Progress")
    open_item["priority"] = {"nativeValue": "Low"}
    open_item["memberships"] = [{"name": "Project X"}]

    stats = compute_stats([closed, open_item])
    assert stats["medianCycleDays"] == 7.0
    assert stats["p85CycleDays"] == 7.0
    assert stats["fixedWithin"]["d7"] == 100.0
    assert stats["byType"][0]["type"] == "Bug"
    assert {row["priority"] for row in stats["byPriority"]} == {"High", "Low"}
    assert stats["byProject"][0]["project"] == "Project X"
    assert len(stats["monthly"]) == 12
    assert stats["monthly"][-1]["month"] == "2026-01"
    assert stats["openAging"]["openCount"] == 1
    assert stats["openAging"]["oldestDays"] == 0
    assert stats["dataQuality"]["distinctAssignees"] == 1
    assert stats["dataQuality"]["withAssigneePct"] == 50.0
    assert stats["dataQuality"]["handoffPct"] == 100.0


def test_compute_stats_handles_empty_input() -> None:
    stats = compute_stats([])
    assert stats["itemCount"] == 0
    assert stats["cycleBucket"] is None
    assert stats["cycleBuckets"]["unknown"] == 0
    assert stats["p75CycleDays"] is None
    assert stats["firstDate"] is None
    assert stats["bugShare"] == 0.0
    assert stats["cancelledCount"] == 0
    assert stats["lowConfidence"] is True
