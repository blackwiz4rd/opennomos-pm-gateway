# Survey insights: standard-format data and aggregates

`pm_gateway.insights` provides the canonical definitions of the aggregates
copied from `public-site` into the external survey. It is pure and offline: it
reads plain dictionaries in the standard WorkItem wire shape and never opens a
network connection or a credential. The TypeScript implementation in
`public-site/src/lib/survey/` mirrors `compute_stats()`.

## Producing a standard-format file

With the in-process SDK:

```python
import asyncio
import json
import os

from pm_gateway import Operation, PMGateway, Provider

async def main() -> None:
    gateway = PMGateway()
    page = await gateway.execute(
        Operation.LIST_WORK_ITEMS,
        provider=Provider.JIRA,
        credential=os.environ["JIRA_API_TOKEN"],  # email:api-token
        base_url=os.environ["JIRA_BASE_URL"],
        workspaceId="your-workspace-id",
        containerId="your-project-id",
        limit=50,
    )
    with open("work-items.json", "w", encoding="utf-8") as handle:
        json.dump([item.to_dict() for item in page.items], handle)

asyncio.run(main())
```

Or over HTTP:

```sh
curl -H "Authorization: Bearer $PM_GATEWAY_API_TOKEN" \
  -H "X-PM-Provider: jira" \
  -H "X-PM-Provider-Credential: $JIRA_API_TOKEN" \
  -H "X-PM-Provider-Base-Url: https://example.atlassian.net" \
  'https://localhost:8080/pm/v1/workspaces/WS/containers/PROJECT/work-items?limit=50' \
  > page.json
```

Save the `items` array as `work-items.json` and select **Tool compatibile con lo
standard → JSON** in the site. Follow pagination with `nextCursor` when needed.

## Minimal fields consumed

`compute_stats()` only reads `id`, `title`, `status.name`, `status.category`,
`itemType.name`, `labels[].name`, `dates.createdAt`, `dates.completedAt` and
`source.provider`. Descriptions, comments and attachments are ignored, so
exports can be trimmed before upload.

## Outputs

`compute_stats(items)` returns:
`itemCount`, `bugCount`, `completedCount`, `cancelledCount`, `providers`,
first/last date, `months`, `bugsPerMonth`, `completedPerMonth`, `cycleDays`,
`medianCycleDays`, `p75CycleDays`, `p85CycleDays`, `p90CycleDays`,
`cycleBucket`, `cycleBuckets`, `fixedWithin` (`d3`/`d7`/`d15`/`d30` shares),
`bugShare`, `doneRate`, `stateCounts`, `itemTypes`, breakdowns `byType`,
`byPriority`, `byProject`, a 12-entry `monthly` flow series, `openAging`
buckets, `dataQuality` coverage percentages, and a `lowConfidence` flag. The
site renders these values as a plain-text block with a single copy button; it
does not ask the survey questions or compute an hours-gained estimate.
