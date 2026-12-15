"""ManageEngine ServiceDesk Plus Cloud provider adapter.

ServiceDesk Plus Cloud exposes a REST API v3 under
``https://<service-domain>/app/<portal>/api/v3``. Authentication is Zoho
OAuth 2.0: the gateway exchanges a refresh token for a short-lived access
token and sends it as ``Authorization: Zoho-oauthtoken <token>``.

Tickets are mapped onto the provider-neutral work-item contract. ServiceDesk
Plus has no project/board hierarchy, so the adapter exposes a single
``requests`` container and keeps ITSM attributes (site, department, category,
urgency, impact, ...) in ``custom_fields`` plus the native payload in ``raw``.
The API returns datetime values as ``{"value": <epoch millis>, ...}`` objects.

This adapter is authored against the published ServiceDesk Plus Cloud API v3
documentation and has not been validated against a live portal.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from pm_gateway.adapters.models import NormalizedWorkItem
from pm_gateway.adapters.normalization import (
    format_date,
    format_datetime,
    normalize_priority_value,
    normalize_state_category,
)
from pm_gateway.security import expose_upstream_errors, provider_timeout_seconds

logger = logging.getLogger("pm_gateway.adapters.servicedeskplus")

PROVIDER_KEY = "servicedeskplus"
API_VERSION_PATH = "/api/v3"
DEFAULT_PORTAL = "itdesk"
DEFAULT_REGION = "com"
ACCEPT_HEADER = "application/vnd.manageengine.sdp.v3+json"
_TOKEN_EXPIRY_SKEW_SECONDS = 60.0
_DEFAULT_MAX_PAGES = 1000
_PAGE_SIZE = 100

# region -> (ServiceDesk product host, Zoho accounts host)
REGION_HOSTS: dict[str, tuple[str, str]] = {
    "com": ("sdpondemand.manageengine.com", "accounts.zoho.com"),
    "eu": ("sdpondemand.manageengine.eu", "accounts.zoho.eu"),
    "in": ("sdpondemand.manageengine.in", "accounts.zoho.in"),
    "au": ("sdpondemand.manageengine.com.au", "accounts.zoho.com.au"),
    "cn": ("sdpondemand.manageengine.cn", "accounts.zoho.com.cn"),
    "jp": ("sdpondemand.manageengine.jp", "accounts.zoho.jp"),
}

_STATE_CATEGORY_FALLBACKS = {
    "new": "unstarted",
    "assigned": "started",
    "in progress": "started",
    "on hold": "started",
    "pending": "started",
    "awaiting input": "started",
    "resolved": "completed",
    "closed": "completed",
    "completed": "completed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "rejected": "cancelled",
}

_DEFAULT_STATES = (
    ("Open", "unstarted"),
    ("In Progress", "started"),
    ("On Hold", "started"),
    ("Resolved", "completed"),
    ("Closed", "completed"),
)


class ServiceDeskPlusAPIError(RuntimeError):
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


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _identifier(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    text = str(value).strip()
    return text or None


def _ref(value: Any) -> tuple[str | None, str | None]:
    """Return ``(id, name)`` for an SDP reference object or scalar."""
    if isinstance(value, dict):
        return (
            _identifier(value.get("id")),
            _identifier(value.get("name")) or _identifier(value.get("display_value")),
        )
    if value is None:
        return None, None
    text = str(value).strip()
    return None, text or None


def _datetime(value: Any) -> str | None:
    """Normalize an SDP datetime object, epoch millis, or ISO string."""
    if value is None:
        return None
    if isinstance(value, dict):
        raw = value.get("value")
        if raw is None:
            return format_datetime(value.get("display_value"))
    else:
        raw = value
    if isinstance(raw, (int, float)):
        try:
            return format_datetime(
                _from_epoch_ms(float(raw))
            )
        except (OverflowError, OSError, ValueError):
            return None
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit() and len(text) >= 10:
        try:
            return format_datetime(_from_epoch_ms(float(text)))
        except (OverflowError, OSError, ValueError):
            pass
    return format_datetime(text)


def _from_epoch_ms(value: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(value / 1000.0, tz=UTC).isoformat()


def _date(value: Any) -> str | None:
    return format_date(_datetime(value))


def _state_category(name: str | None, *, is_closed: bool = False) -> str | None:
    if is_closed and not name:
        return "completed"
    if not name:
        return None
    normalized = normalize_state_category(name)
    if normalized:
        return normalized
    return _STATE_CATEGORY_FALLBACKS.get(name.strip().lower())


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _max_pages() -> int:
    value = _env_int("PM_GATEWAY_SERVICEDESKPLUS_MAX_PAGES", _DEFAULT_MAX_PAGES)
    return value if value > 0 else _DEFAULT_MAX_PAGES


def _parse_credential(credential: str) -> dict[str, Any]:
    """Parse an SDP Cloud credential.

    Accepted shapes:
    - JSON object with ``client_id``, ``client_secret``, ``refresh_token`` and
      optional ``region``, ``portal``, ``access_token``, ``accounts_url``.
    - ``zoho:<client_id>:<client_secret>:<refresh_token>``.
    - A bare OAuth access token (or ``access_token:<token>``).
    """
    text = str(credential or "").strip()
    if not text:
        raise ValueError(
            "A ServiceDesk Plus Cloud credential is required: a Zoho OAuth "
            "access token or a JSON/client_id:client_secret:refresh_token object."
        )
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "ServiceDesk Plus Cloud JSON credential is not valid JSON."
            ) from exc
        if not isinstance(payload, dict):
            raise ValueError(
                "ServiceDesk Plus Cloud JSON credential must be a JSON object."
            )
        client_id = str(payload.get("client_id") or "").strip()
        client_secret = str(payload.get("client_secret") or "").strip()
        refresh_token = str(payload.get("refresh_token") or "").strip()
        access_token = str(payload.get("access_token") or "").strip()
        if not access_token and not (client_id and client_secret and refresh_token):
            raise ValueError(
                "ServiceDesk Plus Cloud JSON credential requires either "
                "access_token or client_id, client_secret, and refresh_token."
            )
        region = str(payload.get("region") or DEFAULT_REGION).strip().lower()
        if region not in REGION_HOSTS:
            raise ValueError(
                f"Unsupported ServiceDesk Plus Cloud region '{region}'. "
                f"Supported regions: {', '.join(sorted(REGION_HOSTS))}."
            )
        return {
            "client_id": client_id or None,
            "client_secret": client_secret or None,
            "refresh_token": refresh_token or None,
            "access_token": access_token or None,
            "region": region,
            "portal": str(payload.get("portal") or "").strip() or None,
            "accounts_url": str(payload.get("accounts_url") or "").strip() or None,
        }

    lowered = text.lower()
    if lowered.startswith("zoho:"):
        parts = text.split(":", 3)
        if len(parts) != 4 or not all(part.strip() for part in parts[1:]):
            raise ValueError(
                "ServiceDesk Plus Cloud Zoho credentials must be "
                "zoho:<client_id>:<client_secret>:<refresh_token>."
            )
        return {
            "client_id": parts[1].strip(),
            "client_secret": parts[2].strip(),
            "refresh_token": parts[3].strip(),
            "access_token": None,
            "region": DEFAULT_REGION,
            "portal": None,
            "accounts_url": None,
        }

    if lowered.startswith("access_token:"):
        text = text[len("access_token:") :].strip()
    if not text:
        raise ValueError("A ServiceDesk Plus Cloud access token is required.")
    return {
        "client_id": None,
        "client_secret": None,
        "refresh_token": None,
        "access_token": text,
        "region": DEFAULT_REGION,
        "portal": None,
        "accounts_url": None,
    }


def _normalize_base_url(base_url: str | None, *, region: str, portal: str) -> str:
    """Return the API root ending in ``/app/<portal>/api/v3``."""
    service_host = REGION_HOSTS[region][0]
    if not base_url or not base_url.strip():
        return f"https://{service_host}/app/{portal}{API_VERSION_PATH}"
    value = base_url.strip().rstrip("/")
    parsed = urlsplit(value)
    if not parsed.scheme or not parsed.hostname:
        raise ValueError("ServiceDesk Plus Cloud base URL must be an absolute URL.")
    path = parsed.path.rstrip("/")
    if path.endswith(API_VERSION_PATH):
        return value
    if "/app/" in path:
        return f"{value}{API_VERSION_PATH}"
    if path in {"", "/"}:
        origin = f"{parsed.scheme}://{parsed.netloc}"
        return f"{origin}/app/{portal}{API_VERSION_PATH}"
    return f"{value}{API_VERSION_PATH}"


def _web_root(api_base_url: str) -> str:
    parsed = urlsplit(api_base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    path = path.removesuffix(API_VERSION_PATH)
    return f"{origin}{path}" if path else origin


class ServiceDeskPlusProvider:
    provider_key = PROVIDER_KEY

    def __init__(
        self,
        credential: str,
        base_url: str | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._credential = credential
        parsed = _parse_credential(credential)
        self._client_id = parsed["client_id"]
        self._client_secret = parsed["client_secret"]
        self._refresh_token = parsed["refresh_token"]
        self._fixed_access_token = parsed["access_token"]
        self._region = parsed["region"]
        portal = parsed["portal"] or DEFAULT_PORTAL
        self._base_url = _normalize_base_url(
            base_url, region=self._region, portal=portal
        )
        self._web_root = _web_root(self._base_url)
        _, accounts_host = REGION_HOSTS[self._region]
        accounts_base = parsed["accounts_url"] or f"https://{accounts_host}"
        self._token_url = f"{accounts_base.rstrip('/')}/oauth/v2/token"
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._access_token: str | None = self._fixed_access_token
        self._token_expires_at: float = 0.0
        self._lock = asyncio.Lock()
        self._token_lock = asyncio.Lock()

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def token_url(self) -> str:
        return self._token_url

    @property
    def region(self) -> str:
        return self._region

    def _sanitize(self, text: str) -> str:
        value = str(text or "")
        secrets = {
            self._credential,
            self._client_secret,
            self._refresh_token,
            self._access_token or "",
        }
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[redacted]")
        return value[:500]

    def _can_refresh(self) -> bool:
        return bool(self._client_id and self._client_secret and self._refresh_token)

    async def _http_client(self) -> httpx.AsyncClient:
        if self._client is None:
            async with self._lock:
                if self._client is None:
                    self._client = httpx.AsyncClient(
                        timeout=provider_timeout_seconds(),
                        follow_redirects=False,
                        transport=self._transport,
                    )
        return self._client

    async def invalidate(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception as exc:
                logger.debug("Ignored exception: %s", type(exc).__name__)
        self._client = None

    async def _access_token_value(self, *, force_refresh: bool = False) -> str:
        if self._fixed_access_token and not self._can_refresh():
            return self._fixed_access_token
        now = time.monotonic()
        if (
            not force_refresh
            and self._access_token
            and self._token_expires_at > now + _TOKEN_EXPIRY_SKEW_SECONDS
        ):
            return self._access_token
        async with self._token_lock:
            now = time.monotonic()
            if (
                not force_refresh
                and self._access_token
                and self._token_expires_at > now + _TOKEN_EXPIRY_SKEW_SECONDS
            ):
                return self._access_token
            if self._fixed_access_token and not self._can_refresh():
                return self._fixed_access_token
            if not self._can_refresh():
                raise ServiceDeskPlusAPIError(
                    "ServiceDesk Plus Cloud access token expired and no "
                    "refresh-token credentials were supplied.",
                    status_code=401,
                    code="authentication_error",
                )
            try:
                token_client = await self._http_client()
                response = await token_client.post(
                    self._token_url,
                    data={
                        "grant_type": "refresh_token",
                        "client_id": self._client_id,
                        "client_secret": self._client_secret,
                        "refresh_token": self._refresh_token,
                    },
                    headers={"Accept": "application/json"},
                    timeout=provider_timeout_seconds(),
                )
            except httpx.TransportError as exc:
                raise ServiceDeskPlusAPIError(
                    self._sanitize(f"token refresh failed: {exc}"),
                    code="connection_error",
                    retryable=True,
                ) from exc
            payload: dict[str, Any] = {}
            try:
                payload = _as_dict(response.json())
            except ValueError:
                payload = {}
            token = payload.get("access_token")
            if response.status_code >= 400 or not token:
                error = payload.get("error")
                detail = error or payload.get("error_description") or "token refresh failed"
                raise ServiceDeskPlusAPIError(
                    self._sanitize(f"ServiceDesk Plus Cloud authentication failed: {detail}"),
                    status_code=response.status_code if response.status_code >= 400 else 401,
                    code=str(error) if error else "authentication_error",
                )
            self._access_token = str(token)
            try:
                expires_in = float(payload.get("expires_in") or 3600)
            except (TypeError, ValueError):
                expires_in = 3600.0
            self._token_expires_at = time.monotonic() + max(expires_in, 0.0)
            return self._access_token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        input_data: dict[str, Any] | None = None,
        retry: bool = True,
        _refreshed: bool = False,
    ) -> dict[str, Any]:
        """Call the SDP API and return the parsed JSON response."""
        token = await self._access_token_value()
        url = f"{self._base_url}{path}"
        headers = {
            "Accept": ACCEPT_HEADER,
            "Authorization": f"Zoho-oauthtoken {token}",
        }
        encoded = json.dumps(input_data) if input_data is not None else None
        kwargs: dict[str, Any] = {"headers": headers}
        if method.upper() == "GET":
            if encoded is not None:
                kwargs["params"] = {"input_data": encoded}
        else:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            if encoded is not None:
                kwargs["content"] = urlencode({"input_data": encoded})
        attempts = _provider_attempts() if retry else 1
        backoff = _retry_backoff()
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                client = await self._http_client()
                response = await client.request(method, url, **kwargs)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt >= attempts:
                    raise ServiceDeskPlusAPIError(
                        self._sanitize(f"{method.upper()} {path} failed: {exc}"),
                        code="connection_error",
                        retryable=True,
                    ) from exc
                await asyncio.sleep(backoff * (2 ** (attempt - 1)))
                continue
            if response.status_code == 401 and not _refreshed and self._can_refresh():
                self._access_token = None
                self._token_expires_at = 0.0
                await self._access_token_value(force_refresh=True)
                return await self._request(
                    method,
                    path,
                    input_data=input_data,
                    retry=retry,
                    _refreshed=True,
                )
            payload: dict[str, Any] = {}
            try:
                parsed = response.json()
                payload = _as_dict(parsed)
            except ValueError:
                payload = {}
            if response.status_code >= 400:
                raise self._error_from_payload(payload, response.status_code)
            self._raise_for_status_payload(payload, response.status_code)
            return payload
        raise ServiceDeskPlusAPIError(
            self._sanitize(f"{method.upper()} {path} failed: {last_exc}"),
            code="connection_error",
            retryable=True,
        )

    def _error_from_payload(
        self, payload: dict[str, Any], status_code: int
    ) -> ServiceDeskPlusAPIError:
        status = _as_dict(payload.get("response_status"))
        status_list = payload.get("response_status") if isinstance(payload.get("response_status"), list) else []
        entries = status_list or ([status] if status else [])
        messages: list[str] = []
        code: str | None = None
        for entry in entries:
            item = _as_dict(entry)
            if item.get("status_code") is not None and code is None:
                code = str(item.get("status_code"))
            for message in _as_list(item.get("messages")):
                msg = _as_dict(message)
                text = msg.get("message") or msg.get("field") or ""
                if text:
                    messages.append(str(text))
        detail = "; ".join(messages) if messages else "ServiceDesk Plus Cloud request failed"
        if not expose_upstream_errors():
            detail = f"ServiceDesk Plus Cloud request failed (HTTP {status_code})"
        return ServiceDeskPlusAPIError(
            self._sanitize(detail),
            status_code=status_code,
            code=code or f"http_{status_code}",
        )

    def _raise_for_status_payload(
        self, payload: dict[str, Any], status_code: int
    ) -> None:
        raw_status = payload.get("response_status")
        entries = raw_status if isinstance(raw_status, list) else [raw_status]
        for entry in entries:
            item = _as_dict(entry)
            if not item:
                continue
            status = str(item.get("status") or "").strip().lower()
            code = item.get("status_code")
            if status and status not in {"success", "ok"}:
                raise self._error_from_payload(payload, status_code)
            if isinstance(code, int) and code not in {200, 201, 2000}:
                raise self._error_from_payload(payload, status_code)

    async def validate_slug(self, slug: str) -> dict | None:
        try:
            await self.list_projects(slug)
            return {"slug": slug, "valid": True, "projects_count": 1}
        except Exception:
            return None

    async def list_projects(self, workspace_slug: str) -> list[dict]:
        return [
            {
                "id": "requests",
                "name": "Requests",
                "kind": "project",
                "url": self._web_root,
            }
        ]

    def _to_item(
        self, raw: dict[str, Any], project_id: str = "requests"
    ) -> dict[str, Any]:
        status_id, status_name = _ref(raw.get("status"))
        priority_name = _ref(raw.get("priority"))[1] or _ref(raw.get("urgency"))[1]
        requester_id, requester_name = _ref(raw.get("requester"))
        technician_id, technician_name = _ref(raw.get("technician"))
        group_id, group_name = _ref(raw.get("group"))
        category_name = _ref(raw.get("category"))[1]
        subcategory_name = _ref(raw.get("subcategory"))[1]
        site_id, site_name = _ref(raw.get("site"))
        department_id, department_name = _ref(raw.get("department"))
        request_type = _ref(raw.get("request_type"))[1]
        request_id = _identifier(raw.get("id")) or ""
        is_closed = bool(raw.get("is_closed")) or status_name is not None and status_name.strip().lower() in {"closed", "resolved"}
        completed_at = _datetime(raw.get("completed_time")) or _datetime(
            raw.get("resolved_time")
        )
        components = [name for name in (category_name, subcategory_name) if name]
        custom_fields: dict[str, Any] = {}
        for key, value in (
            ("site", site_name),
            ("siteId", site_id),
            ("department", department_name),
            ("departmentId", department_id),
            ("group", group_name),
            ("groupId", group_id),
            ("category", category_name),
            ("subcategory", subcategory_name),
            ("urgency", _ref(raw.get("urgency"))[1]),
            ("impact", _ref(raw.get("impact"))[1]),
            ("requestType", request_type),
            ("serviceCategory", _ref(raw.get("service_category"))[1]),
            ("mode", _ref(raw.get("mode"))[1]),
            ("level", _ref(raw.get("level"))[1]),
            ("item", _ref(raw.get("item"))[1]),
            ("template", _ref(raw.get("template"))[1]),
        ):
            if value is not None:
                custom_fields[key] = value
        return NormalizedWorkItem(
            id=request_id,
            identifier=_identifier(raw.get("display_id")) or request_id or None,
            title=str(raw.get("subject") or ""),
            description=raw.get("description"),
            description_content_type="text/html" if raw.get("description") else None,
            description_html=raw.get("description"),
            url=None,
            state=status_name,
            state_id=status_id or status_name,
            state_category=_state_category(status_name, is_closed=is_closed),
            priority=priority_name,
            priority_value=normalize_priority_value(priority_name, PROVIDER_KEY),
            start_date=_date(raw.get("scheduled_start_time")),
            due_date=_date(raw.get("due_by_time")),
            completed_at=completed_at,
            created_at=_datetime(raw.get("created_time")),
            updated_at=_datetime(raw.get("last_updated_time")),
            assignee=technician_name,
            assignee_id=technician_id,
            creator=requester_name,
            creator_id=requester_id,
            team_id=department_id,
            team_name=department_name,
            labels=[],
            item_type=request_type or "request",
            components=components,
            custom_fields=custom_fields,
            memberships=[],
            provider=PROVIDER_KEY,
            raw=raw,
        ).model_dump()

    async def list_work_items(
        self,
        workspace_slug: str,
        project_id: str,
        expand: str | None = None,
        board_id: str | None = None,
        sprint_ids: list[str] | None = None,
    ) -> list[dict]:
        if board_id or sprint_ids:
            raise ValueError("ServiceDesk Plus Cloud does not support boards or iterations.")
        items: list[dict] = []
        seen: set[str] = set()
        start_index = 1
        for _ in range(_max_pages()):
            payload = await self._request(
                "GET",
                "/requests",
                input_data={
                    "list_info": {
                        "row_count": _PAGE_SIZE,
                        "start_index": start_index,
                        "sort_field": "last_updated_time",
                        "sort_order": "asc",
                    }
                },
            )
            rows = _as_list(payload.get("requests"))
            for row in rows:
                raw = _as_dict(row)
                request_id = _identifier(raw.get("id"))
                if request_id and request_id in seen:
                    continue
                if request_id:
                    seen.add(request_id)
                items.append(self._to_item(raw, project_id or "requests"))
            list_info = _as_dict(payload.get("list_info"))
            has_more = bool(list_info.get("has_more_rows"))
            if not rows or not has_more:
                break
            start_index += len(rows)
        return items

    async def get_work_item(
        self, workspace_slug: str, project_id: str, work_item_id: str
    ) -> dict:
        payload = await self._request(
            "GET", f"/requests/{_path_id(work_item_id)}"
        )
        raw = _as_dict(payload.get("request"))
        if not raw:
            raise ServiceDeskPlusAPIError(
                "The requested ServiceDesk Plus request was not found.",
                status_code=404,
                code="not_found",
            )
        return self._to_item(raw, project_id or "requests")

    async def list_states(
        self, workspace_slug: str, project_id: str, board_id: str | None = None
    ) -> list[dict]:
        # ServiceDesk Plus Cloud does not publish a dedicated statuses endpoint.
        # Derive the portal's observable statuses from recent requests and fall
        # back to the standard portal statuses when the portal has no tickets.
        statuses: dict[str, dict[str, Any]] = {}
        try:
            payload = await self._request(
                "GET",
                "/requests",
                input_data={
                    "list_info": {
                        "row_count": _PAGE_SIZE,
                        "start_index": 1,
                        "sort_field": "last_updated_time",
                        "sort_order": "desc",
                    }
                },
            )
            for row in _as_list(payload.get("requests")):
                status_id, status_name = _ref(_as_dict(row).get("status"))
                name = status_name or status_id
                if not name or name in statuses:
                    continue
                statuses[name] = {
                    "id": status_id or name,
                    "name": name,
                    "group": _state_category(name) or name,
                }
        except ServiceDeskPlusAPIError:
            statuses = {}
        if statuses:
            return list(statuses.values())
        return [
            {"id": name, "name": name, "group": group}
            for name, group in _DEFAULT_STATES
        ]

    async def update_work_item(
        self,
        workspace_slug: str,
        project_id: str,
        work_item_id: str,
        data: dict,
    ) -> dict:
        payload = data or {}
        target = payload.get("state")
        if target is None or str(target).strip() == "":
            raise ValueError("A target ServiceDesk Plus status is required.")
        request: dict[str, Any] = {}
        target_text = str(target).strip()
        request["status"] = (
            {"id": target_text} if target_text.isdigit() else {"name": target_text}
        )
        if payload.get("title") is not None:
            request["subject"] = str(payload["title"])
        if payload.get("description") is not None:
            request["description"] = str(payload["description"])
        if payload.get("priority") is not None:
            priority = str(payload["priority"]).strip()
            request["priority"] = (
                {"id": priority} if priority.isdigit() else {"name": priority}
            )
        if payload.get("due_date") is not None:
            request["due_by_time"] = _to_sdp_datetime(payload["due_date"])
        await self._request(
            "PUT",
            f"/requests/{_path_id(work_item_id)}",
            input_data={"request": request},
            retry=False,
        )
        return await self.get_work_item(workspace_slug, project_id, work_item_id)

    async def create_work_item(
        self, workspace_slug: str, project_id: str, data: dict
    ) -> dict:
        payload = data or {}
        subject = payload.get("title") or payload.get("subject")
        if not subject or not str(subject).strip():
            raise ValueError("ServiceDesk Plus Cloud requires a non-empty subject.")
        request: dict[str, Any] = {"subject": str(subject).strip()}
        if payload.get("description") is not None:
            request["description"] = str(payload["description"])
        if payload.get("priority") is not None:
            priority = str(payload["priority"]).strip()
            request["priority"] = (
                {"id": priority} if priority.isdigit() else {"name": priority}
            )
        if payload.get("state") is not None:
            status = str(payload["state"]).strip()
            request["status"] = (
                {"id": status} if status.isdigit() else {"name": status}
            )
        if payload.get("due_date") is not None:
            request["due_by_time"] = _to_sdp_datetime(payload["due_date"])
        if payload.get("assignee_id") is not None:
            request["technician"] = {"id": str(payload["assignee_id"])}
        if payload.get("assignee") is not None and payload.get("assignee_id") is None:
            request["technician"] = {"name": str(payload["assignee"])}
        if payload.get("creator") is not None:
            requester = str(payload["creator"]).strip()
            request["requester"] = (
                {"id": requester} if requester.isdigit() else {"email_id": requester}
            )
        if payload.get("requester_email") is not None:
            request["requester"] = {"email_id": str(payload["requester_email"])}
        for key, source in (
            ("site", "site"),
            ("department", "department"),
            ("category", "category"),
            ("subcategory", "subcategory"),
            ("group", "group"),
        ):
            value = payload.get(key)
            if value is None:
                continue
            text = str(value).strip()
            request[key] = {"id": text} if text.isdigit() else {"name": text}
        custom = payload.get("custom_fields")
        if isinstance(custom, dict) and custom:
            request["udf_fields"] = custom

        response = await self._request(
            "POST", "/requests", input_data={"request": request}, retry=False
        )
        created = _as_dict(response.get("request"))
        request_id = _identifier(created.get("id"))
        if request_id:
            return await self.get_work_item(
                workspace_slug, project_id or "requests", request_id
            )
        if created:
            return self._to_item(created, project_id or "requests")
        raise ServiceDeskPlusAPIError(
            "ServiceDesk Plus Cloud did not return the created request.",
            code="invalid_response",
        )

    async def list_comments(
        self, workspace_slug: str, project_id: str, work_item_id: str
    ) -> list[dict]:
        comments: list[dict[str, Any]] = []
        seen: set[str] = set()
        start_index = 1
        for _ in range(_max_pages()):
            payload = await self._request(
                "GET",
                f"/requests/{_path_id(work_item_id)}/notes",
                input_data={
                    "list_info": {
                        "row_count": _PAGE_SIZE,
                        "start_index": start_index,
                        "sort_field": "created_time",
                        "sort_order": "asc",
                    }
                },
            )
            rows = _as_list(payload.get("notes"))
            for row in rows:
                raw = _as_dict(row)
                note_id = _identifier(raw.get("id"))
                if note_id and note_id in seen:
                    continue
                if note_id:
                    seen.add(note_id)
                author_id, author_name = _ref(
                    raw.get("added_by")
                    or raw.get("created_by")
                    or raw.get("owner")
                    or raw.get("technician")
                )
                comments.append(
                    {
                        "id": note_id or "",
                        "body": str(raw.get("description") or ""),
                        "content_type": "text/html",
                        "author": {
                            "id": author_id,
                            "display_name": author_name,
                        }
                        if (author_id or author_name)
                        else None,
                        "created_at": _datetime(raw.get("created_time")),
                        "updated_at": _datetime(raw.get("last_updated_time")),
                    }
                )
            list_info = _as_dict(payload.get("list_info"))
            has_more = bool(list_info.get("has_more_rows"))
            if not rows or not has_more:
                break
            start_index += len(rows)
        return comments

    async def add_comment(
        self,
        workspace_slug: str,
        project_id: str,
        work_item_id: str,
        body: str,
        *,
        show_to_requester: bool = False,
    ) -> dict:
        text = str(body or "").strip()
        if not text:
            raise ValueError("A non-empty note description is required.")
        response = await self._request(
            "POST",
            f"/requests/{_path_id(work_item_id)}/notes",
            input_data={
                "request_note": {
                    "description": text,
                    "show_to_requester": bool(show_to_requester),
                    "mark_first_response": False,
                    "add_to_linked_requests": False,
                    "notify_technician": False,
                }
            },
            retry=False,
        )
        raw = _as_dict(response.get("request_note"))
        note_id = _identifier(raw.get("id"))
        return {
            "id": note_id or "",
            "body": str(raw.get("description") or text),
            "content_type": "text/html",
            "created_at": _datetime(raw.get("created_time")),
            "updated_at": _datetime(raw.get("last_updated_time")),
        }

    async def list_attachments(
        self, workspace_slug: str, project_id: str, work_item_id: str
    ) -> list[dict]:
        payload = await self._request(
            "GET", f"/requests/{_path_id(work_item_id)}"
        )
        raw = _as_dict(payload.get("request"))
        attachments: list[dict[str, Any]] = []
        for entry in _as_list(raw.get("attachments")):
            item = _as_dict(entry)
            attachment_id = _identifier(item.get("file_id")) or _identifier(
                item.get("id")
            )
            if not attachment_id and not item.get("name"):
                continue
            size = item.get("size")
            try:
                size_bytes = int(size) if size is not None else None
            except (TypeError, ValueError):
                size_bytes = None
            attachments.append(
                {
                    "id": attachment_id or str(item.get("name")),
                    "name": str(item.get("name") or attachment_id or ""),
                    "media_type": item.get("content_type"),
                    "size_bytes": size_bytes,
                    "url": item.get("content_url") or item.get("url"),
                    "created_at": _datetime(item.get("created_time")),
                }
            )
        return attachments

    async def list_boards(
        self, workspace_slug: str, project_id: str
    ) -> list[dict]:
        return []

    async def list_sprints(
        self,
        workspace_slug: str,
        project_id: str,
        board_id: str | None = None,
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


def _path_id(value: str) -> str:
    from pm_gateway.security import path_segment

    return path_segment(str(value))


def _to_sdp_datetime(value: Any) -> dict[str, str]:
    """Convert an ISO date/datetime string to SDP's epoch-millis object."""
    from datetime import UTC, datetime

    text = str(value).strip()
    try:
        if len(text) == 10:
            parsed = datetime.fromisoformat(text).replace(tzinfo=UTC)
        else:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            "ServiceDesk Plus Cloud due_date must be an ISO date or datetime."
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return {"value": str(int(parsed.timestamp() * 1000))}



def _provider_attempts() -> int:
    return max(1, _env_int("PM_GATEWAY_PROVIDER_ATTEMPTS", 3))


def _retry_backoff() -> float:
    raw = os.getenv("PM_GATEWAY_PROVIDER_RETRY_BACKOFF_SECONDS", "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.5
    return value if value >= 0 else 0.5
