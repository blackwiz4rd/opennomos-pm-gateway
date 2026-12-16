"""Salesforce Service Cloud provider.

Maps Service Cloud records onto the gateway work-item contract. The Salesforce
console itself is a UI; this adapter talks to the documented REST API with a
caller-supplied OAuth access token.

Container IDs select the record family and, for cases, the filter:

``cases``
    Every case the integration user can see. Also the default when the
    container is omitted.
``case-record-type:<DeveloperName>``
    Cases of one case record type.
``case-queue:<GroupId>``
    Cases owned by one queue.
``knowledge:<Language>``
    Published, latest Knowledge article versions.
``messaging``
    Messaging sessions (one conversation each).
``agent-work``
    Omni-Channel AgentWork records (one routing assignment each).

Salesforce has no project/board/sprint model, so boards and iterations are not
supported. Only cases can transition; the other families are read-only.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from pm_gateway.adapters.models import NormalizedWorkItem
from pm_gateway.adapters.normalization import (
    format_date,
    format_datetime,
    normalize_priority_value,
    normalize_state_category,
)
from pm_gateway.adapters.salesforce_auth import (
    SalesforceAuthError,
    SalesforceCredential,
    SalesforceTokenSource,
    parse_credential,
)
from pm_gateway.security import provider_timeout_seconds

logger = logging.getLogger("pm_gateway.adapters.salesforce")

DEFAULT_API_VERSION = "v64.0"
DEFAULT_KNOWLEDGE_LANGUAGE = "en_US"

_PAGE_CAP = 2000
_DEFAULT_MAX_ITEMS = 500
_DEFAULT_MAX_CONTAINERS = 200

_SF_ID_RE = re.compile(r"^[A-Za-z0-9]{15,18}$")
_SOQL_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,80}$")
_API_VERSION_RE = re.compile(r"^v\d{2,3}\.0$")

_CASE_FIELDS = (
    "Id",
    "CaseNumber",
    "Subject",
    "Description",
    "Status",
    "Priority",
    "OwnerId",
    "Owner.Name",
    "CreatedById",
    "CreatedBy.Name",
    "CreatedDate",
    "LastModifiedDate",
    "ClosedDate",
    "IsClosed",
    "Type",
    "Origin",
    "Reason",
    "IsEscalated",
    "AccountId",
    "ContactId",
    "EntitlementId",
    "SlaStartDate",
    "IsStopped",
    "RecordTypeId",
    "RecordType.DeveloperName",
)

_KNOWLEDGE_FIELDS = (
    "Id",
    "KnowledgeArticleId",
    "ArticleNumber",
    "Title",
    "Summary",
    "UrlName",
    "Language",
    "PublishStatus",
    "IsLatestVersion",
    "LastPublishedDate",
    "CreatedDate",
    "LastModifiedDate",
)

_MESSAGING_FIELDS = (
    "Id",
    "Status",
    "OwnerId",
    "Owner.Name",
    "StartTime",
    "EndTime",
    "CreatedDate",
    "LastModifiedDate",
    "ConversationId",
    "CaseId",
    "MessagingChannelId",
    "MessagingEndUserId",
)

_AGENT_WORK_FIELDS = (
    "Id",
    "Status",
    "UserId",
    "User.Name",
    "WorkItemId",
    "ServiceChannelId",
    "OriginalOwnerId",
    "RequestDateTime",
    "AcceptDateTime",
    "CloseDateTime",
    "CapacityWeight",
    "CreatedDate",
    "LastModifiedDate",
)

_OBJECTS = {
    "case": "Case",
    "knowledge": "Knowledge__kav",
    "messaging": "MessagingSession",
    "agent-work": "AgentWork",
}

_FIELDS = {
    "case": _CASE_FIELDS,
    "knowledge": _KNOWLEDGE_FIELDS,
    "messaging": _MESSAGING_FIELDS,
    "agent-work": _AGENT_WORK_FIELDS,
}

_CASE_STATE_CATEGORY = {
    "new": "unstarted",
    "open": "unstarted",
    "assigned": "unstarted",
    "in progress": "started",
    "working": "started",
    "escalated": "started",
    "pending": "started",
    "reopened": "started",
    "resolved": "completed",
    "solved": "completed",
    "closed": "completed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
}

_KNOWLEDGE_STATE_CATEGORY = {
    "draft": "unstarted",
    "online": "completed",
    "archived": "cancelled",
}

_MESSAGING_STATE_CATEGORY = {
    "active": "started",
    "waiting": "unstarted",
    "ended": "completed",
    "closed": "completed",
}

_AGENT_WORK_STATE_CATEGORY = {
    "opened": "unstarted",
    "assigned": "started",
    "closed": "completed",
    "declined": "cancelled",
}

_STATIC_STATES = {
    "knowledge": (
        {"id": "Draft", "name": "Draft", "group": "unstarted"},
        {"id": "Online", "name": "Online", "group": "completed"},
        {"id": "Archived", "name": "Archived", "group": "cancelled"},
    ),
    "messaging": (
        {"id": "Active", "name": "Active", "group": "started"},
        {"id": "Ended", "name": "Ended", "group": "completed"},
    ),
    "agent-work": (
        {"id": "Opened", "name": "Opened", "group": "unstarted"},
        {"id": "Assigned", "name": "Assigned", "group": "started"},
        {"id": "Closed", "name": "Closed", "group": "completed"},
        {"id": "Declined", "name": "Declined", "group": "cancelled"},
    ),
}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _max_items() -> int:
    value = _env_int("PM_GATEWAY_SALESFORCE_MAX_ITEMS", _DEFAULT_MAX_ITEMS)
    return value if value >= 0 else _DEFAULT_MAX_ITEMS


def _max_containers() -> int:
    value = _env_int("PM_GATEWAY_SALESFORCE_MAX_CONTAINERS", _DEFAULT_MAX_CONTAINERS)
    return value if value > 0 else _DEFAULT_MAX_CONTAINERS


def _api_version() -> str:
    value = os.getenv("PM_GATEWAY_SALESFORCE_API_VERSION", DEFAULT_API_VERSION).strip()
    return value if _API_VERSION_RE.fullmatch(value) else DEFAULT_API_VERSION


def _knowledge_language(value: str | None) -> str:
    value = (value or "").strip() or DEFAULT_KNOWLEDGE_LANGUAGE
    if not _SOQL_TOKEN_RE.fullmatch(value):
        raise ValueError("The Salesforce Knowledge language is not a valid locale.")
    return value


def _normalize_base_url(base_url: str | None) -> str:
    value = (base_url or "").strip().rstrip("/")
    if not value:
        raise ValueError(
            "X-PM-Provider-Base-Url is required for Salesforce: set it to the "
            "org instance URL, for example https://acme.my.salesforce.com."
        )
    parsed = urlsplit(value)
    if not parsed.scheme or not parsed.hostname:
        raise ValueError("The Salesforce instance URL must be an absolute HTTPS URL.")
    return f"{parsed.scheme}://{parsed.netloc}"


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _identifier(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text or None


def _soql_literal(value: str) -> str:
    """Render a SOQL string literal with Salesforce's backslash escaping."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def _sf_id(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not _SF_ID_RE.fullmatch(text):
        raise ValueError(f"{field} must be a Salesforce record ID.")
    return text


def _relationship(record: dict[str, Any], name: str, field: str = "Name") -> str | None:
    related = record.get(name)
    if isinstance(related, dict):
        return _identifier(related.get(field))
    return None


def _state_category(
    status: Any, table: dict[str, str], is_closed: Any = None
) -> str | None:
    if is_closed is True:
        return "completed"
    text = str(status or "").strip().lower()
    if not text:
        return None
    return table.get(text) or normalize_state_category(text)


@dataclass(frozen=True, slots=True)
class _Container:
    family: str
    raw_id: str
    record_type: str | None = None
    queue_id: str | None = None
    language: str | None = None


def _parse_container(container_id: str | None) -> _Container:
    raw = str(container_id or "").strip()
    if not raw or raw.lower() in {"cases", "case"}:
        return _Container("case", raw or "cases")

    prefix, _, value = raw.partition(":")
    prefix = prefix.strip().lower()
    value = value.strip()

    if prefix in {"case-record-type", "record-type"}:
        if not _SOQL_TOKEN_RE.fullmatch(value):
            raise ValueError(
                "Salesforce record type containers use case-record-type:<DeveloperName>."
            )
        return _Container("case", raw, record_type=value)
    if prefix in {"case-queue", "queue"}:
        return _Container("case", raw, queue_id=_sf_id(value, "queueId"))
    if prefix == "knowledge":
        return _Container("knowledge", raw, language=_knowledge_language(value))
    if prefix in {"messaging", "messaging-session"}:
        return _Container("messaging", raw)
    if prefix in {"agent-work", "agentwork"}:
        return _Container("agent-work", raw)

    raise ValueError(f"Unsupported Salesforce container: {raw}")


def _infer_container(container_id: str | None, work_item_id: str) -> _Container:
    container = _parse_container(container_id)
    if container.family != "case" or container.record_type or container.queue_id:
        return container
    prefix = (work_item_id or "")[:3].lower()
    if prefix == "ka0":
        return _Container(
            "knowledge", container.raw_id, language=DEFAULT_KNOWLEDGE_LANGUAGE
        )
    if prefix == "0mw":
        return _Container("messaging", container.raw_id)
    if prefix == "0wa":
        return _Container("agent-work", container.raw_id)
    return container


class SalesforceAPIError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class SalesforceProvider:
    provider_key = "salesforce"

    def __init__(
        self,
        credential: str,
        base_url: str | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        parsed = parse_credential(credential)
        self._credential: SalesforceCredential = parsed
        self._origin = _normalize_base_url(base_url)
        self._api_version = _api_version()
        self._secrets = tuple(secret for secret in parsed.secrets if secret)
        self._auth = SalesforceTokenSource(
            parsed, origin=self._origin, redact=self._sanitize
        )
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._describe_cache: dict[str, dict[str, Any]] = {}
        self._current_token: str | None = None

    # ── transport ──

    def _build_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._origin,
            timeout=provider_timeout_seconds(),
            follow_redirects=False,
            transport=self._transport,
        )

    async def _ensure(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        async with self._lock:
            if self._client is None:
                self._client = self._build_client()
            return self._client

    async def invalidate(self) -> None:
        self._auth.reset()
        self._current_token = None
        client, self._client = self._client, None
        if client is not None:
            try:
                await client.aclose()
            except Exception as exc:
                logger.debug("Ignored exception: %s", type(exc).__name__)

    def _sanitize(self, text: str) -> str:
        value = str(text or "")
        secrets = list(self._secrets)
        if self._current_token:
            secrets.append(self._current_token)
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[redacted]")
        return value[:500]

    def _headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _url(self, path: str) -> str:
        if path.startswith("/services/data/"):
            # Absolute query locators returned by Salesforce (nextRecordsUrl).
            return path
        if not path.startswith("/"):
            path = f"/{path}"
        return f"/services/data/{self._api_version}{path}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        client = await self._ensure()
        token = await self._access_token(client)
        response = await self._send(client, method, path, token, params, json)

        if response.status_code == 401 and self._credential.refreshable:
            token = await self._refresh_token(client)
            response = await self._send(client, method, path, token, params, json)

        if response.status_code >= 400:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            message, code = self._error_details(payload)
            raise SalesforceAPIError(
                f"Salesforce API error: {self._sanitize(message)}"
                if message
                else f"Salesforce returned HTTP {response.status_code}.",
                status_code=response.status_code,
                code=code,
            )

        if response.status_code == 204 or not response.content:
            return None
        try:
            payload = response.json()
        except ValueError as exc:
            raise SalesforceAPIError(
                "Salesforce returned an invalid response."
            ) from exc
        if not isinstance(payload, (dict, list)):
            raise SalesforceAPIError("Salesforce returned an invalid response.")
        return payload

    async def _send(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        token: str,
        params: dict[str, Any] | None,
        json: Any,
    ) -> httpx.Response:
        try:
            return await client.request(
                method,
                self._url(path),
                params=params,
                json=json,
                headers=self._headers(token),
            )
        except httpx.HTTPError as exc:
            raise SalesforceAPIError(
                "The Salesforce request failed.",
                status_code=getattr(exc, "status_code", None),
            ) from exc

    async def _access_token(self, client: httpx.AsyncClient) -> str:
        try:
            token = await self._auth.token(client)
        except SalesforceAuthError as exc:
            raise SalesforceAPIError(
                str(exc), status_code=exc.status_code, code=exc.code
            ) from exc
        self._current_token = token
        return token

    async def _refresh_token(self, client: httpx.AsyncClient) -> str:
        try:
            token = await self._auth.refresh(client)
        except SalesforceAuthError as exc:
            raise SalesforceAPIError(
                str(exc), status_code=exc.status_code, code=exc.code
            ) from exc
        self._current_token = token
        return token

    @staticmethod
    def _error_details(payload: Any) -> tuple[str | None, str | None]:
        """Salesforce errors are a list of ``{message, errorCode}`` objects."""
        if isinstance(payload, list) and payload:
            first = _as_dict(payload[0])
            return _identifier(first.get("message")), _identifier(
                first.get("errorCode")
            )
        if isinstance(payload, dict):
            return (
                _identifier(payload.get("message") or payload.get("error")),
                _identifier(payload.get("errorCode") or payload.get("code")),
            )
        return None, None

    # ── queries ──

    async def _query(
        self, soql: str, *, cap: int | None = None
    ) -> list[dict[str, Any]]:
        limit = cap if cap is not None else _max_items()
        records: list[dict[str, Any]] = []
        payload = await self._request("GET", "/query", params={"q": soql})
        while True:
            if not isinstance(payload, dict):
                break
            batch = payload.get("records")
            if isinstance(batch, list):
                records.extend(record for record in batch if isinstance(record, dict))
            if limit and len(records) >= limit:
                if payload.get("done") is False or len(records) > limit:
                    logger.warning("Salesforce listing truncated at %s items", limit)
                return records[:limit]
            next_url = payload.get("nextRecordsUrl")
            if not next_url or payload.get("done", True):
                break
            payload = await self._request("GET", str(next_url))
        return records

    async def _describe(self, sobject: str) -> dict[str, Any]:
        cached = self._describe_cache.get(sobject)
        if cached is None:
            payload = await self._request("GET", f"/sobjects/{sobject}/describe")
            cached = _as_dict(payload)
            self._describe_cache[sobject] = cached
        return cached

    async def _get_raw(self, family: str, work_item_id: str) -> dict[str, Any]:
        record_id = _sf_id(work_item_id, "workItemId")
        # Fields/objects come from constant maps; the ID is validated and escaped.
        soql = (
            f"SELECT {', '.join(_FIELDS[family])} FROM {_OBJECTS[family]} "  # noqa: S608  # nosec B608
            f"WHERE Id = {_soql_literal(record_id)} LIMIT 1"
        )
        records = await self._query(soql, cap=1)
        if not records:
            raise SalesforceAPIError(
                "The requested Salesforce record was not found.", status_code=404
            )
        return records[0]

    # ── contract methods ──

    async def validate_slug(self, slug: str) -> dict | None:
        try:
            containers = await self.list_projects(slug)
            return {"slug": slug, "valid": True, "projects_count": len(containers)}
        except Exception:
            return None

    async def list_projects(self, workspace_slug: str) -> list[dict]:
        containers: list[dict[str, Any]] = [
            {
                "id": "cases",
                "name": "Cases",
                "kind": "case",
                "url": f"{self._origin}/lightning/o/Case/list",
            }
        ]

        record_types = _as_dict(await self._describe("Case")).get("recordTypeInfos")
        if isinstance(record_types, list):
            for entry in record_types[: _max_containers()]:
                info = _as_dict(entry)
                developer_name = _identifier(info.get("developerName"))
                if not developer_name or info.get("available") is False:
                    continue
                if info.get("active") is False:
                    continue
                containers.append(
                    {
                        "id": f"case-record-type:{developer_name}",
                        "name": str(info.get("name") or developer_name),
                        "kind": "case-record-type",
                        "identifier": developer_name,
                    }
                )

        queues = await self._query(
            "SELECT Id, Name, DeveloperName FROM Group WHERE Type = 'Queue' "
            "ORDER BY Name LIMIT 200",
            cap=_max_containers(),
        )
        for queue in queues:
            queue_id = _identifier(queue.get("Id"))
            if not queue_id:
                continue
            containers.append(
                {
                    "id": f"case-queue:{queue_id}",
                    "name": str(queue.get("Name") or queue_id),
                    "kind": "case-queue",
                    "identifier": queue.get("DeveloperName"),
                }
            )

        language = _knowledge_language(None)
        containers.extend(
            [
                {
                    "id": f"knowledge:{language}",
                    "name": f"Knowledge ({language})",
                    "kind": "knowledge",
                    "identifier": language,
                },
                {"id": "messaging", "name": "Messaging sessions", "kind": "messaging"},
                {"id": "agent-work", "name": "Agent work", "kind": "agent-work"},
            ]
        )
        return containers

    async def list_work_items(
        self,
        workspace_slug: str,
        project_id: str,
        expand: str | None = None,
        board_id: str | None = None,
        sprint_ids: list[str] | None = None,
    ) -> list[dict]:
        if board_id or sprint_ids:
            raise ValueError("Salesforce does not support boards or iterations.")
        container = _parse_container(project_id)
        soql = self._list_query(container)
        records = await self._query(soql)
        return [self._to_item(record, container) for record in records]

    def _list_query(self, container: _Container) -> str:
        fields = ", ".join(_FIELDS[container.family])
        where: list[str] = []

        if container.family == "case":
            if container.record_type:
                where.append(
                    f"RecordType.DeveloperName = {_soql_literal(container.record_type)}"
                )
            if container.queue_id:
                where.append(f"OwnerId = {_soql_literal(container.queue_id)}")
            order = "ORDER BY LastModifiedDate DESC"
        elif container.family == "knowledge":
            where.extend(
                [
                    "PublishStatus = 'Online'",
                    "IsLatestVersion = true",
                    f"Language = {_soql_literal(container.language or DEFAULT_KNOWLEDGE_LANGUAGE)}",
                ]
            )
            order = "ORDER BY LastModifiedDate DESC"
        elif container.family == "messaging":
            order = "ORDER BY StartTime DESC"
        else:
            order = "ORDER BY RequestDateTime DESC"

        clause = f" WHERE {' AND '.join(where)}" if where else ""
        # Fields/objects come from constant maps; values are SOQL-escaped.
        return (
            f"SELECT {fields} FROM {_OBJECTS[container.family]}{clause} {order}"  # noqa: S608  # nosec B608
        )

    async def get_work_item(
        self, workspace_slug: str, project_id: str, work_item_id: str
    ) -> dict:
        container = _infer_container(project_id, work_item_id)
        return self._to_item(
            await self._get_raw(container.family, work_item_id), container
        )

    async def list_states(
        self, workspace_slug: str, project_id: str, board_id: str | None = None
    ) -> list[dict]:
        container = _parse_container(project_id)
        if container.family != "case":
            return [dict(state) for state in _STATIC_STATES.get(container.family, ())]

        fields = _as_dict(await self._describe("Case")).get("fields")
        status_field = None
        if isinstance(fields, list):
            status_field = next(
                (field for field in fields if _as_dict(field).get("name") == "Status"),
                None,
            )
        if not isinstance(status_field, dict):
            return []

        states: list[dict[str, Any]] = []
        for entry in status_field.get("picklistValues") or []:
            value = _as_dict(entry)
            if value.get("active") is False:
                continue
            name = _identifier(value.get("value"))
            if not name:
                continue
            states.append(
                {
                    "id": name,
                    "name": str(value.get("label") or name),
                    "group": _state_category(name, _CASE_STATE_CATEGORY),
                }
            )
        return states

    async def update_work_item(
        self, workspace_slug: str, project_id: str, work_item_id: str, data: dict
    ) -> dict:
        container = _infer_container(project_id, work_item_id)
        if container.family != "case":
            raise ValueError("Only Salesforce cases can change workflow state.")
        target = (data or {}).get("state")
        if not target:
            raise ValueError("A target Salesforce case status is required.")

        states = await self.list_states(workspace_slug, project_id)
        needle = str(target).strip().casefold()
        match = next(
            (
                state
                for state in states
                if needle in {state["id"].casefold(), state["name"].casefold()}
            ),
            None,
        )
        if match is None:
            raise ValueError(f"No Salesforce case status matches '{target}'.")

        await self._request(
            "PATCH",
            f"/sobjects/Case/{quote(_sf_id(work_item_id, 'workItemId'), safe='')}",
            json={"Status": match["name"]},
        )
        return await self.get_work_item(workspace_slug, project_id, work_item_id)

    async def list_comments(
        self, workspace_slug: str, project_id: str, work_item_id: str
    ) -> list[dict]:
        container = _infer_container(project_id, work_item_id)
        if container.family == "messaging":
            return await self._messaging_comments(work_item_id)
        if container.family != "case":
            return []

        record_id = _sf_id(work_item_id, "workItemId")
        # The record ID is validated as a Salesforce ID and SOQL-escaped.
        soql = (
            "SELECT Id, ParentId, CommentBody, CreatedById, CreatedBy.Name, "  # noqa: S608  # nosec B608
            "CreatedDate, LastModifiedDate, IsPublished "
            f"FROM CaseComment WHERE ParentId = {_soql_literal(record_id)} "
            "ORDER BY CreatedDate ASC"
        )
        records = await self._query(soql)
        return [
            {
                "id": str(record.get("Id") or ""),
                "body": str(record.get("CommentBody") or ""),
                "content_type": "text/plain",
                "author": {
                    "id": _identifier(record.get("CreatedById")),
                    "display_name": _relationship(record, "CreatedBy"),
                },
                "created_at": parse_datetime(record.get("CreatedDate")),
                "updated_at": parse_datetime(record.get("LastModifiedDate")),
            }
            for record in records
            if record.get("Id")
        ]

    async def _messaging_comments(self, work_item_id: str) -> list[dict]:
        record_id = _sf_id(work_item_id, "workItemId")
        session = await self._get_raw("messaging", record_id)
        identifier = _identifier(session.get("ConversationId"))
        if not identifier:
            try:
                # The record ID is validated as a Salesforce ID and SOQL-escaped.
                extra = await self._query(
                    "SELECT ConversationId, Conversation.ConversationIdentifier "  # noqa: S608  # nosec B608
                    "FROM MessagingSession "
                    f"WHERE Id = {_soql_literal(record_id)} LIMIT 1",
                    cap=1,
                )
            except SalesforceAPIError:
                extra = []
            if extra:
                conversation = _as_dict(extra[0].get("Conversation"))
                identifier = _identifier(
                    conversation.get("ConversationIdentifier")
                ) or _identifier(extra[0].get("ConversationId"))
        if not identifier:
            return []

        payload = await self._request(
            "GET", f"/connect/conversation/{quote(identifier, safe='')}/entries"
        )
        entries = _as_dict(payload).get("conversationEntries")
        if not isinstance(entries, list):
            entries = _as_dict(payload).get("entries")
        if not isinstance(entries, list):
            return []

        comments: list[dict[str, Any]] = []
        for index, entry in enumerate(entries):
            value = _as_dict(entry)
            sender = _as_dict(value.get("sender"))
            body = value.get("text") or value.get("message") or value.get("body")
            if body is None:
                continue
            comments.append(
                {
                    "id": str(
                        value.get("identifier")
                        or value.get("id")
                        or f"{record_id}-{index}"
                    ),
                    "body": str(body),
                    "content_type": "text/plain",
                    "author": {
                        "id": _identifier(sender.get("id") or sender.get("role")),
                        "display_name": _identifier(
                            sender.get("displayName")
                            or sender.get("name")
                            or sender.get("role")
                        ),
                    },
                    "created_at": parse_datetime(
                        value.get("clientTimestamp")
                        or value.get("timestamp")
                        or value.get("sentAt")
                    ),
                    "updated_at": None,
                }
            )
        return comments

    async def list_attachments(
        self, workspace_slug: str, project_id: str, work_item_id: str
    ) -> list[dict]:
        record_id = _sf_id(work_item_id, "workItemId")
        # The record ID is validated as a Salesforce ID and SOQL-escaped.
        soql = (
            "SELECT ContentDocumentId, ContentDocument.Title, "  # noqa: S608  # nosec B608
            "ContentDocument.FileExtension, ContentDocument.FileType, "
            "ContentDocument.ContentSize, ContentDocument.CreatedDate, "
            "ContentDocument.LastModifiedDate, ContentDocument.LatestPublishedVersionId "
            "FROM ContentDocumentLink "
            f"WHERE LinkedEntityId = {_soql_literal(record_id)}"
        )
        records = await self._query(soql)
        attachments: list[dict[str, Any]] = []
        for record in records:
            document = _as_dict(record.get("ContentDocument"))
            document_id = _identifier(record.get("ContentDocumentId")) or _identifier(
                document.get("Id")
            )
            if not document_id:
                continue
            title = str(document.get("Title") or document_id)
            extension = _identifier(document.get("FileExtension"))
            if extension and not title.lower().endswith(f".{extension.lower()}"):
                title = f"{title}.{extension}"
            version_id = _identifier(document.get("LatestPublishedVersionId"))
            attachments.append(
                {
                    "id": document_id,
                    "name": title,
                    "media_type": _identifier(document.get("FileType")),
                    "size_bytes": document.get("ContentSize"),
                    "url": (
                        f"{self._origin}/services/data/{self._api_version}"
                        f"/sobjects/ContentVersion/{version_id}/VersionData"
                        if version_id
                        else None
                    ),
                    "created_at": parse_datetime(document.get("CreatedDate")),
                    "created_by": None,
                }
            )
        return attachments

    async def list_boards(self, workspace_slug: str, project_id: str) -> list[dict]:
        return []

    async def list_sprints(
        self, workspace_slug: str, project_id: str, board_id: str | None = None
    ) -> list[dict]:
        return []

    async def get_board_scope(
        self,
        workspace_slug: str,
        project_id: str,
        board_id: str | None = None,
        sprint_ids: list[str] | None = None,
    ) -> dict:
        return {"board_id": None, "scope": "all", "sprint": None, "sprints": []}

    # ── mapping ──

    def _to_item(self, record: dict[str, Any], container: _Container) -> dict[str, Any]:
        if container.family == "knowledge":
            return self._knowledge_to_dict(record, container)
        if container.family == "messaging":
            return self._messaging_to_dict(record, container)
        if container.family == "agent-work":
            return self._agent_work_to_dict(record, container)
        return self._case_to_dict(record, container)

    def _case_to_dict(
        self, record: dict[str, Any], container: _Container
    ) -> dict[str, Any]:
        record_id = str(record.get("Id") or "")
        status = record.get("Status")
        custom_fields = {
            key: record[key]
            for key in (
                "Type",
                "Origin",
                "Reason",
                "IsEscalated",
                "AccountId",
                "ContactId",
                "EntitlementId",
                "SlaStartDate",
                "IsStopped",
                "RecordTypeId",
            )
            if record.get(key) not in (None, "", False)
        }
        record_type = _relationship(record, "RecordType", "DeveloperName")
        if record_type:
            custom_fields["RecordType"] = record_type
        return NormalizedWorkItem(
            id=record_id,
            identifier=_identifier(record.get("CaseNumber")),
            title=str(record.get("Subject") or ""),
            description=record.get("Description") or None,
            description_content_type="text/plain"
            if record.get("Description")
            else None,
            url=f"{self._origin}/lightning/r/Case/{record_id}/view"
            if record_id
            else None,
            state=status,
            state_id=_identifier(status),
            state_category=_state_category(
                status, _CASE_STATE_CATEGORY, record.get("IsClosed")
            ),
            priority=record.get("Priority"),
            priority_value=normalize_priority_value(
                record.get("Priority"), "salesforce"
            ),
            start_date=format_date(record.get("SlaStartDate")),
            due_date=None,
            completed_at=parse_datetime(record.get("ClosedDate")),
            created_at=parse_datetime(record.get("CreatedDate")),
            updated_at=parse_datetime(record.get("LastModifiedDate")),
            assignee=_relationship(record, "Owner"),
            assignee_id=_identifier(record.get("OwnerId")),
            creator=_relationship(record, "CreatedBy"),
            creator_id=_identifier(record.get("CreatedById")),
            project_id=container.raw_id,
            project_name=None,
            labels=[],
            item_type="case",
            custom_fields=custom_fields,
            provider="salesforce",
            raw=record,
        ).model_dump()

    def _knowledge_to_dict(
        self, record: dict[str, Any], container: _Container
    ) -> dict[str, Any]:
        record_id = str(record.get("Id") or "")
        status = record.get("PublishStatus")
        return NormalizedWorkItem(
            id=record_id,
            identifier=_identifier(record.get("ArticleNumber")),
            title=str(record.get("Title") or ""),
            description=record.get("Summary") or None,
            description_content_type="text/plain" if record.get("Summary") else None,
            url=(
                f"{self._origin}/lightning/r/Knowledge__kav/{record_id}/view"
                if record_id
                else None
            ),
            state=status,
            state_id=_identifier(status),
            state_category=_state_category(status, _KNOWLEDGE_STATE_CATEGORY),
            completed_at=parse_datetime(record.get("LastPublishedDate"))
            if str(status or "").lower() == "online"
            else None,
            created_at=parse_datetime(record.get("CreatedDate")),
            updated_at=parse_datetime(record.get("LastModifiedDate")),
            project_id=container.raw_id,
            labels=[],
            item_type="knowledge-article",
            custom_fields={
                key: record[key]
                for key in (
                    "Language",
                    "UrlName",
                    "IsLatestVersion",
                    "KnowledgeArticleId",
                )
                if record.get(key) not in (None, "")
            },
            provider="salesforce",
            raw=record,
        ).model_dump()

    def _messaging_to_dict(
        self, record: dict[str, Any], container: _Container
    ) -> dict[str, Any]:
        record_id = str(record.get("Id") or "")
        status = record.get("Status")
        return NormalizedWorkItem(
            id=record_id,
            identifier=_identifier(record.get("ConversationId")) or record_id,
            title=f"Messaging session {record_id}",
            description=None,
            url=(
                f"{self._origin}/lightning/r/MessagingSession/{record_id}/view"
                if record_id
                else None
            ),
            state=status,
            state_id=_identifier(status),
            state_category=_state_category(status, _MESSAGING_STATE_CATEGORY),
            completed_at=parse_datetime(record.get("EndTime"))
            if str(status or "").lower() in {"ended", "closed"}
            else None,
            created_at=parse_datetime(record.get("StartTime"))
            or parse_datetime(record.get("CreatedDate")),
            updated_at=parse_datetime(record.get("LastModifiedDate")),
            assignee=_relationship(record, "Owner"),
            assignee_id=_identifier(record.get("OwnerId")),
            project_id=container.raw_id,
            labels=[],
            item_type="messaging-session",
            custom_fields={
                key: record[key]
                for key in (
                    "ConversationId",
                    "CaseId",
                    "MessagingChannelId",
                    "MessagingEndUserId",
                )
                if record.get(key) not in (None, "")
            },
            provider="salesforce",
            raw=record,
        ).model_dump()

    def _agent_work_to_dict(
        self, record: dict[str, Any], container: _Container
    ) -> dict[str, Any]:
        record_id = str(record.get("Id") or "")
        status = record.get("Status")
        return NormalizedWorkItem(
            id=record_id,
            identifier=_identifier(record.get("WorkItemId")) or record_id,
            title=f"Agent work {record_id}",
            description=None,
            url=(
                f"{self._origin}/lightning/r/AgentWork/{record_id}/view"
                if record_id
                else None
            ),
            state=status,
            state_id=_identifier(status),
            state_category=_state_category(status, _AGENT_WORK_STATE_CATEGORY),
            start_date=format_date(record.get("RequestDateTime")),
            completed_at=parse_datetime(record.get("CloseDateTime")),
            created_at=parse_datetime(record.get("CreatedDate")),
            updated_at=parse_datetime(record.get("LastModifiedDate")),
            assignee=_relationship(record, "User"),
            assignee_id=_identifier(record.get("UserId")),
            project_id=container.raw_id,
            labels=[],
            item_type="agent-work",
            custom_fields={
                key: record[key]
                for key in (
                    "WorkItemId",
                    "ServiceChannelId",
                    "OriginalOwnerId",
                    "CapacityWeight",
                    "AcceptDateTime",
                )
                if record.get(key) not in (None, "")
            },
            provider="salesforce",
            raw=record,
        ).model_dump()


def parse_datetime(value: Any) -> str | None:
    """Keep the ISO-8601 shape Salesforce returns, normalizing offsets."""
    return format_datetime(value)
