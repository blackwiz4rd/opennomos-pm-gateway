"""Jira HTTP provider — implements the generic PMProvider interface via the
generated Jira OpenAPI client."""

from __future__ import annotations

import asyncio
import logging
import os
from types import SimpleNamespace
from typing import Any

import httpx

from pm_gateway.adapters.jira import JiraProvider
from pm_gateway.adapters.normalization import (
    normalize_state_category,
)
from pm_gateway.generated.providers.jira.api.issue_search_api import IssueSearchApi
from pm_gateway.generated.providers.jira.api.issues_api import IssuesApi
from pm_gateway.generated.providers.jira.api.projects_api import ProjectsApi
from pm_gateway.generated.providers.jira.api.workflow_statuses_api import (
    WorkflowStatusesApi,
)
from pm_gateway.generated.providers.jira.api_client import ApiClient
from pm_gateway.generated.providers.jira.configuration import Configuration
from pm_gateway.generated.providers.jira.models.issue_update_details import (
    IssueUpdateDetails,
)
from pm_gateway.security import provider_timeout_seconds

logger = logging.getLogger("pm_gateway.adapters.jira_http")

DEFAULT_BASE_URL = "https://jira.atlassian.net"


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


# Transient DNS/connect failures ("Temporary failure in name resolution",
# connection resets, timeouts) are common on flaky networks. Reads are retried a
# few times with a short exponential backoff before they surface as errors, so a
# brief resolver hiccup does not fail the whole work-item listing.
_DEFAULT_PROVIDER_ATTEMPTS = 3
_RETRY_BACKOFF_SECONDS = 0.5
_TRANSIENT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)


def _provider_attempts() -> int:
    return max(
        1, _env_int("PM_GATEWAY_PROVIDER_ATTEMPTS", _DEFAULT_PROVIDER_ATTEMPTS)
    )


def _parse_backoff() -> float:
    raw = os.getenv("PM_GATEWAY_PROVIDER_RETRY_BACKOFF_SECONDS", "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _RETRY_BACKOFF_SECONDS
    return value if value >= 0 else _RETRY_BACKOFF_SECONDS


def _as_dict(value: Any) -> dict[str, Any]:
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if isinstance(value, dict):
        return dict(value)
    return {}


def _to_obj(value: Any) -> Any:
    if isinstance(value, dict):
        return SimpleNamespace(**{k: _to_obj(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_to_obj(v) for v in value]
    return value


class JiraHttpAPIError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.retryable = retryable


class JiraHttpProvider:
    provider_key = "jira"

    def __init__(self, credential: str, base_url: str | None = None, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._credential = credential
        self._email, self._token = self._parse_credential(credential)
        if not base_url:
            raise ValueError("X-PM-Provider-Base-Url is required for Jira.")
        self._base_url = base_url.strip().rstrip("/")
        self._transport = transport
        self._client: ApiClient | None = None
        self._projects: ProjectsApi | None = None
        self._search: IssueSearchApi | None = None
        self._issues: IssuesApi | None = None
        self._statuses: WorkflowStatusesApi | None = None
        self._lock = asyncio.Lock()

    @staticmethod
    def _parse_credential(credential: str) -> tuple[str, str]:
        key, separator, token = str(credential or "").partition(":")
        key, token = key.strip(), token.strip()
        if not separator or not key or not token:
            raise ValueError("Jira credential must be in format: email:api-token")
        return key, token

    async def _ensure(self):
        if self._projects is not None:
            return self._projects, self._search, self._issues, self._statuses
        async with self._lock:
            if self._projects is None:
                config = Configuration()
                config.host = self._base_url
                config.username = self._email
                config.password = self._token
                client = ApiClient(config)
                if self._transport is not None:
                    client.rest_client.pool_manager = httpx.AsyncClient(transport=self._transport)
                self._client = client
                self._projects = ProjectsApi(client)
                self._search = IssueSearchApi(client)
                self._issues = IssuesApi(client)
                self._statuses = WorkflowStatusesApi(client)
            return self._projects, self._search, self._issues, self._statuses

    async def invalidate(self) -> None:
        if self._client is not None:
            try:
                await self._client.close()
            except Exception as exc:
                logger.debug("Ignored exception: %s", type(exc).__name__)
        self._client = None
        self._projects = None
        self._search = None
        self._issues = None
        self._statuses = None

    def _sanitize(self, text: str) -> str:
        value = str(text or "")
        for secret in {self._credential, self._token, self._email}:
            if secret:
                value = value.replace(secret, "[redacted]")
        return value[:500]

    async def _call_with_retry(self, operation: str, call, *, retry: bool = True):
        """Run a provider call, retrying transient network failures.

        Only idempotent reads should pass ``retry=True``. Writes run once so a
        retried request cannot duplicate a mutation.
        """
        attempts = _provider_attempts() if retry else 1
        backoff = _parse_backoff()
        for attempt in range(1, attempts + 1):
            try:
                return await call()
            except _TRANSIENT_ERRORS as exc:
                if attempt >= attempts:
                    raise JiraHttpAPIError(
                        self._sanitize(f"{operation} failed: {exc}"),
                        code="connection_error",
                        retryable=True,
                    ) from exc
                delay = backoff * (2 ** (attempt - 1))
                logger.warning(
                    "Jira %s transient network error (attempt %d/%d), retrying in %.2fs: %s",
                    operation,
                    attempt,
                    attempts,
                    delay,
                    self._sanitize(str(exc)),
                )
                await asyncio.sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    async def validate_slug(self, slug: str) -> dict | None:
        try:
            projects = await self.list_projects(slug)
            return {"slug": slug, "valid": True, "projects_count": len(projects)}
        except Exception:
            return None

    async def list_projects(self, workspace_slug: str) -> list[dict]:
        projects_api, *_ = await self._ensure()
        try:
            page = await self._call_with_retry(
                "list_projects",
                lambda: projects_api.search_projects(
                    max_results=50, _request_timeout=provider_timeout_seconds()
                ),
            )
        except JiraHttpAPIError:
            raise
        except Exception as exc:
            raise JiraHttpAPIError(self._sanitize(str(exc)), status_code=getattr(exc, "status", None)) from exc
        values = getattr(page, "values", None) or []
        out = []
        for p in values:
            raw = _as_dict(p)
            shim = SimpleNamespace(key=raw.get("key"), name=raw.get("name"), id=raw.get("id"))
            out.append(JiraProvider._project_to_dict(shim))
        return out

    async def list_work_items(self, workspace_slug: str, project_id: str, expand: str | None = None, board_id: str | None = None, sprint_ids: list[str] | None = None) -> list[dict]:
        _, search_api, *_ = await self._ensure()
        jql = f'project = "{project_id}" ORDER BY updated DESC'
        try:
            result = await self._call_with_retry(
                "list_work_items",
                lambda: search_api.search_and_reconsile_issues_using_jql(
                    jql=jql,
                    max_results=100,
                    fields=["*all"],
                    expand="renderedFields",
                    _request_timeout=provider_timeout_seconds(),
                ),
            )
        except JiraHttpAPIError:
            raise
        except Exception as exc:
            raise JiraHttpAPIError(self._sanitize(str(exc)), status_code=getattr(exc, "status", None)) from exc
        issues = getattr(result, "issues", None) or []
        out = []
        for issue in issues:
            raw = _as_dict(issue)
            fields = _to_obj(raw.get("fields") or {})
            rendered = _to_obj(raw.get("renderedFields") or {})
            shim = SimpleNamespace(key=raw.get("key"), fields=fields, renderedFields=rendered, id=raw.get("id"))
            out.append(JiraProvider._issue_to_dict(shim))
        return out

    async def get_work_item(self, workspace_slug: str, project_id: str, work_item_id: str) -> dict:
        _, _, issues_api, _ = await self._ensure()
        try:
            issue = await self._call_with_retry(
                "get_work_item",
                lambda: issues_api.get_issue(
                    issue_id_or_key=work_item_id,
                    fields=["*all"],
                    expand="renderedFields",
                    _request_timeout=provider_timeout_seconds(),
                ),
            )
        except JiraHttpAPIError:
            raise
        except Exception as exc:
            raise JiraHttpAPIError(self._sanitize(str(exc)), status_code=getattr(exc, "status", None)) from exc
        raw = _as_dict(issue)
        fields = _to_obj(raw.get("fields") or {})
        rendered = _to_obj(raw.get("renderedFields") or {})
        shim = SimpleNamespace(key=raw.get("key"), fields=fields, renderedFields=rendered, id=raw.get("id"))
        if not raw.get("key") and not raw.get("id"):
            raise JiraHttpAPIError("The requested Jira issue was not found.", status_code=404)
        return JiraProvider._issue_to_dict(shim)

    async def list_states(self, workspace_slug: str, project_id: str, board_id: str | None = None) -> list[dict]:
        *_, statuses_api = await self._ensure()
        try:
            statuses = await self._call_with_retry(
                "list_states",
                lambda: statuses_api.get_statuses(
                    _request_timeout=provider_timeout_seconds()
                ),
            )
        except JiraHttpAPIError:
            raise
        except Exception as exc:
            raise JiraHttpAPIError(self._sanitize(str(exc)), status_code=getattr(exc, "status", None)) from exc
        out = []
        for s in (statuses or []):
            raw = _as_dict(s)
            cat = (raw.get("statusCategory") or {}).get("name")
            out.append({"id": str(raw.get("id")), "name": raw.get("name"), "group": normalize_state_category(cat) or raw.get("name"), "description": raw.get("description")})
        return out

    async def update_work_item(self, workspace_slug: str, project_id: str, work_item_id: str, data: dict) -> dict:
        target = (data or {}).get("state")
        if not target:
            raise ValueError("A target Jira status is required.")
        states = await self.list_states(workspace_slug, project_id)
        needle = str(target).strip().casefold()
        match = next((s for s in states if needle in {str(s["id"]).casefold(), str(s["name"]).casefold()}), None)
        # A caller may pass a global Jira *status* id (e.g. "3", as returned by
        # list_states and stored in column state mappings). Issue transitions
        # expose their target under `to`, whose id is per-workflow and often
        # differs from that global status id. Resolve the status name as an
        # additional needle so a status id can be matched against `to.name`.
        needles = {needle}
        if match is not None:
            needles.add(str(match["name"]).casefold())
        _, _, issues_api, _ = await self._ensure()
        # If the issue is already in the target state there is no outgoing
        # transition to it, and Jira's transitions endpoint will not contain a
        # matching entry. Treat that as a successful no-op rather than an error
        # (common after a failed run is restarted and the state was already set).
        try:
            current = await self.get_work_item(workspace_slug, project_id, work_item_id)
            current_id = str(current.get("state_id") or "").casefold()
            current_name = str(current.get("state") or "").casefold()
            if (current_id and current_id in needles) or (current_name and current_name in needles):
                return current
        except Exception:
            logger.debug("Could not read current Jira status for %s", work_item_id, exc_info=True)
        # find transition
        try:
            transitions = await self._call_with_retry(
                "get_transitions",
                lambda: issues_api.get_transitions(
                    issue_id_or_key=work_item_id,
                    _request_timeout=provider_timeout_seconds(),
                ),
            )
        except JiraHttpAPIError:
            raise
        except Exception as exc:
            raise JiraHttpAPIError(self._sanitize(str(exc)), status_code=getattr(exc, "status", None)) from exc
        trans_list = getattr(transitions, "transitions", None)
        if trans_list is None:
            trans_list = _as_dict(transitions).get("transitions", [])
        transition_id = None
        for t in (trans_list or []):
            raw = _as_dict(t)
            to_raw = _as_dict(raw.get("to"))
            candidates = {
                str(raw.get("id", "")).casefold(),
                str(raw.get("name", "")).casefold(),
                str(to_raw.get("id", "")).casefold(),
                str(to_raw.get("name", "")).casefold(),
            }
            if needles & candidates:
                transition_id = raw.get("id")
                break
        if transition_id is None:
            available = [
                f"{_as_dict(t).get('id')}:{_as_dict(t).get('name')}"
                for t in (trans_list or [])
            ]
            logger.warning(
                "No Jira transition to %s (needles=%s) for %s; available=%s",
                target, sorted(needles), work_item_id, available,
            )
            raise ValueError(f"No Jira transition matches '{target}' for issue {work_item_id}.")
        try:
            await issues_api.do_transition(
                issue_id_or_key=work_item_id,
                issue_update_details=IssueUpdateDetails(
                    transition={"id": str(transition_id)}
                ),
                _request_timeout=provider_timeout_seconds(),
            )
        except JiraHttpAPIError:
            raise
        except Exception as exc:
            raise JiraHttpAPIError(self._sanitize(str(exc)), status_code=getattr(exc, "status", None)) from exc
        return await self.get_work_item(workspace_slug, project_id, work_item_id)

    async def list_boards(self, workspace_slug: str, project_id: str) -> list[dict]:
        return []

    async def list_sprints(self, workspace_slug: str, project_id: str, board_id: str | None = None) -> list[dict]:
        return []

    async def get_board_scope(self, workspace_slug: str, project_id: str, board_id: str | None = None, sprint_ids: list[str] | None = None) -> dict:
        return {"board_id": None, "scope": "all", "sprint": None, "sprints": []}
