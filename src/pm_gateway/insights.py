"""Pure, provider-neutral aggregates for the public-site export analyzer.

This module is the canonical Python reference for the TypeScript implementation
in ``public-site/src/lib/survey/``. It operates on plain dictionaries in the
standard WorkItem wire shape (camelCase as produced by ``as_work_item``) and
does not depend on the HTTP service, adapters or any provider credential.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from statistics import median
from typing import Any

from pm_gateway.adapters.normalization import normalize_state_category

_BUG_WORDS = ("bug", "defect", "error", "incident", "difetto", "errore")
_NON_FIX_STATE = re.compile(r"discard|duplicat|not reproduced|won'?t fix|cancel|annull", re.IGNORECASE)


def _parse_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, 12, tzinfo=UTC)
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    for fmt in (
        "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
        "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d",
        "%m/%d/%Y",
    ):
        try:
            parsed = datetime.strptime(text, fmt)
            if "%H" not in fmt and "%M" not in fmt:
                parsed = parsed.replace(hour=12)
            return parsed.replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _days_between(start: Any, end: Any) -> float | None:
    a, b = _parse_datetime(start), _parse_datetime(end)
    if a is None or b is None:
        return None
    if a.tzinfo is None:
        a = a.replace(tzinfo=UTC)
    if b.tzinfo is None:
        b = b.replace(tzinfo=UTC)
    days = (b - a).total_seconds() / 86400
    return days if days >= 0 else None


def _cycle_bucket(days: float | None) -> str | None:
    if days is None:
        return None
    if days < 3:
        return "lt3"
    if days <= 7:
        return "d3_7"
    if days <= 15:
        return "d8_15"
    if days <= 30:
        return "d16_30"
    return "gt30"


def _is_bug(item: Mapping[str, Any]) -> bool:
    candidates = [item.get("itemType"), *(label.get("name") for label in (item.get("labels") or []) if isinstance(label, dict))]
    return any(word in str(value).lower() for value in candidates if value for word in _BUG_WORDS)


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, math.ceil(len(ordered) * fraction) - 1)
    return ordered[max(index, 0)]


def _rounded(value: float | None) -> float | None:
    return round(value, 1) if value is not None else None


def _pct(part: int, total: int) -> float:
    return round(part / total * 100, 1) if total else 0.0


def _last_months(end: datetime | None, count: int) -> list[str]:
    end = end or datetime.now(UTC)
    months: list[str] = []
    year, month = end.year, end.month
    for offset in range(count - 1, -1, -1):
        total = year * 12 + (month - 1) - offset
        months.append(f"{total // 12:04d}-{total % 12 + 1:02d}")
    return months


def compute_stats(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate standard-format work items into the metrics copied to the survey."""
    dates = [
        parsed for item in items
        for parsed in (_parse_datetime((item.get("dates") or {}).get("createdAt")),
                       _parse_datetime((item.get("dates") or {}).get("updatedAt")),
                       _parse_datetime((item.get("dates") or {}).get("completedAt")))
        if parsed is not None
    ]
    dates.sort()
    first, last = (dates[0], dates[-1]) if dates else (None, None)
    months = max(1.0, (last - first).total_seconds() / (86400 * 30.44)) if first and last else 1.0

    def category_of(item: Mapping[str, Any]) -> str | None:
        status = item.get("status") or {}
        name = status.get("name")
        if name and _NON_FIX_STATE.search(str(name)):
            return "cancelled"
        return status.get("category") or normalize_state_category(name)

    def is_cancelled(item: Mapping[str, Any]) -> bool:
        return category_of(item) == "cancelled"

    def is_completed(item: Mapping[str, Any]) -> bool:
        if is_cancelled(item):
            return False
        return category_of(item) == "completed" or bool((item.get("dates") or {}).get("completedAt"))

    def cycle_days_of(item: Mapping[str, Any]) -> float | None:
        if is_cancelled(item):
            return None
        dates_of = item.get("dates") or {}
        return _days_between(dates_of.get("createdAt"), dates_of.get("completedAt"))

    bugs = [item for item in items if _is_bug(item)]
    completed = sum(1 for item in items if is_completed(item))
    cancelled = sum(1 for item in items if is_cancelled(item))

    cycle_items = [item for item in (bugs or items) if not is_cancelled(item)]
    cycle_days = [days for item in cycle_items if (days := cycle_days_of(item)) is not None]
    median_days = median(cycle_days) if cycle_days else None
    p75 = _percentile(cycle_days, 0.75)
    p85 = _percentile(cycle_days, 0.85)
    p90 = _percentile(cycle_days, 0.90)

    buckets: dict[str, int] = {"lt3": 0, "d3_7": 0, "d8_15": 0, "d16_30": 0, "gt30": 0, "unknown": 0}
    for days in cycle_days:
        buckets[_cycle_bucket(days) or "unknown"] += 1

    fixed_within = {
        "d3": _pct(sum(1 for days in cycle_days if days <= 3), len(cycle_days)),
        "d7": _pct(sum(1 for days in cycle_days if days <= 7), len(cycle_days)),
        "d15": _pct(sum(1 for days in cycle_days if days <= 15), len(cycle_days)),
        "d30": _pct(sum(1 for days in cycle_days if days <= 30), len(cycle_days)),
    }

    states: dict[str, int] = {}
    for item in items:
        status = item.get("status") or {}
        key = status.get("name") or status.get("category") or "Senza stato"
        states[key] = states.get(key, 0) + 1

    type_groups: dict[str, list[dict[str, Any]]] = {}
    priority_groups: dict[str, list[dict[str, Any]]] = {}
    project_groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        type_name = (item.get("itemType") or {}).get("name") or "Senza tipo"
        priority = item.get("priority") or {}
        priority_raw = priority.get("nativeValue") if priority.get("nativeValue") is not None else priority.get("level")
        priority_name = str(priority_raw).strip() if priority_raw not in (None, "") else "Senza priorità"
        memberships = item.get("memberships") or []
        project_name = (memberships[0] or {}).get("name") if memberships else None
        project_name = project_name or "Senza progetto"
        type_groups.setdefault(type_name, []).append(item)
        priority_groups.setdefault(priority_name, []).append(item)
        project_groups.setdefault(project_name, []).append(item)

    def summarize(group: list[dict[str, Any]]) -> tuple[float | None, float | None]:
        values = [days for item in group if (days := cycle_days_of(item)) is not None]
        return _percentile(values, 0.5), _percentile(values, 0.75)

    by_type = sorted(
        (
            {
                "type": type_name,
                "count": len(group),
                "completed": sum(1 for item in group if is_completed(item)),
                "cancelled": sum(1 for item in group if is_cancelled(item)),
                "open": sum(1 for item in group if not is_completed(item) and not is_cancelled(item)),
                "medianCycleDays": _rounded(summarize(group)[0]),
                "p75CycleDays": _rounded(summarize(group)[1]),
            }
            for type_name, group in type_groups.items()
        ),
        key=lambda row: row["count"], reverse=True,
    )

    by_priority = sorted(
        (
            {
                "priority": name,
                "count": len(group),
                "completed": sum(1 for item in group if is_completed(item)),
                "open": sum(1 for item in group if not is_completed(item) and not is_cancelled(item)),
                "medianCycleDays": _rounded(summarize(group)[0]),
                "p75CycleDays": _rounded(summarize(group)[1]),
            }
            for name, group in priority_groups.items()
        ),
        key=lambda row: row["count"], reverse=True,
    )

    by_project = sorted(
        (
            {
                "project": name,
                "count": len(group),
                "bugCount": sum(1 for item in group if _is_bug(item)),
                "medianCycleDays": _rounded(_percentile(
                    [days for item in group if _is_bug(item) and (days := cycle_days_of(item)) is not None], 0.5)),
            }
            for name, group in project_groups.items()
        ),
        key=lambda row: row["count"], reverse=True,
    )

    month_keys = _last_months(last, 12)
    month_index = {key: index for index, key in enumerate(month_keys)}
    monthly = [{"month": month, "created": 0, "completed": 0, "bugsCreated": 0, "bugsCompleted": 0} for month in month_keys]
    for item in items:
        created_dt = _parse_datetime((item.get("dates") or {}).get("createdAt"))
        if created_dt and (key := created_dt.strftime("%Y-%m")) in month_index:
            point = monthly[month_index[key]]
            point["created"] += 1
            if _is_bug(item):
                point["bugsCreated"] += 1
        if is_completed(item):
            completed_dt = _parse_datetime((item.get("dates") or {}).get("completedAt"))
            if completed_dt and (key := completed_dt.strftime("%Y-%m")) in month_index:
                point = monthly[month_index[key]]
                point["completed"] += 1
                if _is_bug(item):
                    point["bugsCompleted"] += 1

    reference = (last or datetime.now(UTC)).timestamp()
    open_items = [item for item in items if not is_completed(item) and not is_cancelled(item)]
    open_ages = [
        age for item in open_items
        if (created_dt := _parse_datetime((item.get("dates") or {}).get("createdAt")))
        and (age := (reference - created_dt.timestamp()) / 86400) >= 0
    ]
    open_aging = {
        "openCount": len(open_items),
        "oldestDays": round(max(open_ages)) if open_ages else None,
        "buckets": {
            "d0_7": sum(1 for age in open_ages if age <= 7),
            "d8_30": sum(1 for age in open_ages if 7 < age <= 30),
            "d31_90": sum(1 for age in open_ages if 30 < age <= 90),
            "gt90": sum(1 for age in open_ages if age > 90),
        },
    }

    with_assignee = sum(1 for item in items if item.get("assignees"))
    assignee_names = {
        (person.get("id") or person.get("displayName") or "")
        for item in items for person in (item.get("assignees") or []) if isinstance(person, dict)
    }
    assignee_names.discard("")
    handoff_candidates = [
        item for item in items
        if (item.get("creator") or {}).get("displayName")
        and (item.get("assignees") or [{}])[0].get("displayName")
    ]
    handoffs = [
        item for item in handoff_candidates
        if (item.get("creator") or {}).get("displayName") != (item.get("assignees") or [{}])[0].get("displayName")
    ]
    completed_items = [item for item in items if is_completed(item)]

    return {
        "itemCount": len(items),
        "bugCount": len(bugs),
        "completedCount": completed,
        "cancelledCount": cancelled,
        "providers": sorted({(item.get("source") or {}).get("provider") for item in items if (item.get("source") or {}).get("provider")}),
        "firstDate": first.isoformat() if first else None,
        "lastDate": last.isoformat() if last else None,
        "months": round(months, 1),
        "bugsPerMonth": round(len(bugs) / months, 1),
        "completedPerMonth": round(completed / months, 1),
        "cycleDays": cycle_days,
        "medianCycleDays": _rounded(median_days),
        "p75CycleDays": _rounded(p75),
        "p85CycleDays": _rounded(p85),
        "p90CycleDays": _rounded(p90),
        "cycleBucket": _cycle_bucket(median_days),
        "cycleBuckets": buckets,
        "fixedWithin": fixed_within,
        "bugShare": _pct(len(bugs), len(items)),
        "doneRate": _pct(completed, len(items)),
        "stateCounts": states,
        "itemTypes": sorted({(item.get("itemType") or {}).get("name") for item in items if (item.get("itemType") or {}).get("name")}),
        "byType": by_type,
        "byPriority": by_priority,
        "byProject": by_project,
        "monthly": monthly,
        "openAging": open_aging,
        "dataQuality": {
            "withStatusPct": _pct(sum(1 for item in items if (item.get("status") or {}).get("name")), len(items)),
            "withPriorityPct": _pct(sum(1 for item in items if item.get("priority")), len(items)),
            "withAssigneePct": _pct(with_assignee, len(items)),
            "withCreatedPct": _pct(sum(1 for item in items if _parse_datetime((item.get("dates") or {}).get("createdAt"))), len(items)),
            "withCompletedPct": _pct(sum(1 for item in completed_items if (item.get("dates") or {}).get("completedAt")), len(completed_items)),
            "unassignedPct": _pct(len(items) - with_assignee, len(items)),
            "handoffPct": _pct(len(handoffs), len(handoff_candidates)),
            "distinctAssignees": len(assignee_names),
        },
        "lowConfidence": completed < 10 or len(cycle_days) < 5,
    }
