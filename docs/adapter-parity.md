# Adapter parity with the public-site survey tool

The export analyzer in `public-site/src/lib/survey/` reads **export files**, not live APIs.
It mirrors this package's adapter semantics: each provider parser produces a
`NormalizedWorkItem` (the TS twin of `adapters/models.py`) and a single
`asWorkItem()` projection (the twin of `adapters/serialization.py::as_work_item`)
emits the standard `WorkItem` shape.

| pm-gateway adapter | TS parser | Export consumed | Key fields mapped | Known divergences |
| --- | --- | --- | --- | --- |
| `adapters/jira.py` / `jira_http.py` | `adapters/jira.ts` | JQL CSV or saved API `issues` JSON | key → id/identifier, summary, issuetype, status category, created/resolutiondate, assignee, priority, labels | CSV lacks native IDs and `status.id`; category inferred from status name |
| `adapters/trello.py` | `adapters/trello.ts` | Board JSON (`cards`, `lists`, `actions`) | list name → state, `createCard` → createdAt, `updateCard(closed)` → completedAt, members, labels | No board-level revision or ETag; dates from actions only |
| `adapters/plane.py` | `adapters/plane.ts` | Project CSV/JSON | identifier, name, state, created/completed, assignee, estimate | Custom fields and memberships are not exported |
| `adapters/planner.py` | `adapters/planner.ts` | Plan CSV | title, bucket → state, created/completed, assignee, priority 0–10 | Numeric priority mapping identical to `serialization.py` |
| `adapters/asana.py` | `adapters/asana.ts` | Project CSV or API JSON | task name, sections → state, created/completed, assignee, memberships | Multiple project memberships are preserved only in the JSON path |
| `adapters/monday.py` | `adapters/monday.ts` | Board CSV | item name, group → state, Status/Person/Date columns | Column names are per-board; aliases cover common defaults |
| `adapters/clickup.py` | `adapters/clickup.ts` | List CSV | task name, created/closed dates, status, assignee, tags, list | Custom fields not included |
| `adapters/basecamp.py` | `adapters/basecamp.ts` | Project JSON export | todos, todolists → state, people → assignee, completed | Comments/attachments ignored |
| `adapters/github.py` | `adapters/github.ts` | `gh issue list --json …` or saved API JSON | number, title, state, createdAt/closedAt, labels, assignees, repo | Pull request semantics not exported |
| `adapters/celoxis.py` | `adapters/celoxis.ts` | Task CSV | task name, created/completed, status, owner, project | API v2-only fields absent |
| `adapters/salesforce.py` | `adapters/salesforce.ts` | Cases report CSV | Case Number, Subject, Status, Priority, Owner, Created/Closed Date, record type/queue | Only the `cases` family; Knowledge/Messaging/AgentWork not exported |
| `adapters/compliant.py` | `adapters/compliant.ts` | Standard JSON (`items` array) | pass-through of the standard WorkItem shape | None — payload is already normalized |

Shared normalization is also mirrored:

- `adapters/normalization.py::normalize_state_category` → `normalization.ts::normalizeStateCategory`
- `adapters/normalization.py::normalize_priority_value` → `normalization.ts::normalizePriorityValue`
- `adapters/serialization.py::_PRIORITY_LEVELS` → `normalization.ts::normalizePriorityLevel`

The nine tools in the README table without an adapter (Smartsheet, Airtable,
Linear, Notion, Microsoft Project, Wrike, Zoho Projects, GitLab Issues, Azure
DevOps) keep their export guidance in the site but use the generic CSV parser;
there is no Python adapter to mirror.

When changing an adapter's field mapping here, update the corresponding TS
parser and its fixture in `public-site/src/lib/survey/survey.test.ts`.
