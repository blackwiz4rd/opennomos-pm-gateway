from __future__ import annotations

import asyncio
import copy
from typing import Any
from urllib.parse import parse_qs, unquote

import httpx
import pytest

from pm_gateway.adapters.salesforce import SalesforceAPIError, SalesforceProvider

CREDENTIAL = "salesforce-access-token"
INSTANCE = "https://acme.my.salesforce.com"
CASE_ID = "500000000000001AAA"
CASE_ID_2 = "500000000000002AAA"

CASE: dict[str, Any] = {
    "attributes": {
        "type": "Case",
        "url": f"/services/data/v64.0/sobjects/Case/{CASE_ID}",
    },
    "Id": CASE_ID,
    "CaseNumber": "00001042",
    "Subject": "Ship the Salesforce adapter",
    "Description": "Ships the integration.",
    "Status": "In Progress",
    "Priority": "High",
    "OwnerId": "005000000000001AAA",
    "Owner": {"attributes": {"type": "Name"}, "Name": "Ada Lovelace"},
    "CreatedById": "005000000000002AAA",
    "CreatedBy": {"attributes": {"type": "Name"}, "Name": "Grace Hopper"},
    "CreatedDate": "2026-01-01T10:00:00.000+0000",
    "LastModifiedDate": "2026-01-02T11:30:00.000+0000",
    "ClosedDate": None,
    "IsClosed": False,
    "Type": "Question",
    "Origin": "Web",
    "Reason": None,
    "IsEscalated": False,
    "AccountId": "001000000000001AAA",
    "ContactId": None,
    "EntitlementId": None,
    "SlaStartDate": "2026-01-01T10:00:00.000+0000",
    "IsStopped": False,
    "RecordTypeId": "012000000000001AAA",
    "RecordType": {"attributes": {"type": "RecordType"}, "DeveloperName": "Support"},
}

CLOSED_CASE = {
    **CASE,
    "Id": CASE_ID_2,
    "CaseNumber": "00001043",
    "Subject": "Closed case",
    "Status": "Closed",
    "IsClosed": True,
    "ClosedDate": "2026-01-03T09:00:00.000+0000",
}

DESCRIBE: dict[str, Any] = {
    "name": "Case",
    "fields": [
        {
            "name": "Status",
            "type": "picklist",
            "picklistValues": [
                {"value": "New", "label": "New", "active": True},
                {"value": "In Progress", "label": "In Progress", "active": True},
                {"value": "Closed", "label": "Closed", "active": True},
                {"value": "Retired", "label": "Retired", "active": False},
            ],
        }
    ],
    "recordTypeInfos": [
        {
            "recordTypeId": "012000000000001AAA",
            "name": "Support",
            "developerName": "Support",
            "active": True,
            "available": True,
        },
        {
            "recordTypeInfos": "unused",
            "recordTypeId": "012000000000009AAA",
            "name": "Hidden",
            "developerName": "Hidden",
            "active": True,
            "available": False,
        },
    ],
}

QUEUE = {
    "Id": "00G000000000001AAA",
    "Name": "Support queue",
    "DeveloperName": "Support",
}


class FakeSalesforce:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.cases = [copy.deepcopy(CASE), copy.deepcopy(CLOSED_CASE)]
        self.queues = [QUEUE]
        self.comments: list[dict[str, Any]] = []
        self.attachments: list[dict[str, Any]] = []
        self.knowledge: list[dict[str, Any]] = []
        self.messaging: list[dict[str, Any]] = []
        self.agent_work: list[dict[str, Any]] = []
        self.entries: dict[str, list[dict[str, Any]]] = {}
        self.describe = DESCRIBE
        self.page_size: int | None = None
        self.error_status: int | None = None
        self.error_body: Any = None
        self.last_patch: dict[str, Any] | None = None
        self.last_patch_id: str | None = None

    # -- fake server -------------------------------------------------

    def _family(self, query: str) -> str | None:
        for marker, family in (
            ("FROM CaseComment", "comments"),
            ("FROM ContentDocumentLink", "attachments"),
            ("FROM Knowledge__kav", "knowledge"),
            ("FROM MessagingSession", "messaging"),
            ("FROM AgentWork", "agent_work"),
            ("FROM Group", "queues"),
            ("FROM Case", "cases"),
        ):
            if marker in query:
                return family
        return None

    def handler(self, request: httpx.Request) -> httpx.Response:
        params = parse_qs(request.url.query.decode())
        self.requests.append(
            {
                "method": request.method,
                "path": request.url.path,
                "query": params,
                "json": None,
                "authorization": request.headers.get("authorization"),
            }
        )
        if self.error_status is not None:
            return httpx.Response(self.error_status, json=self.error_body)

        path = request.url.path
        if path == "/services/data/v64.0/query":
            return self._query(params.get("q", [""])[0], params)
        if path == "/services/data/v64.0/sobjects/Case/describe":
            return httpx.Response(200, json=self.describe)
        if path.startswith("/services/data/v64.0/sobjects/Case/"):
            case_id = path.rsplit("/", 1)[-1]
            if request.method == "PATCH":
                body = dict(
                    request.content and __import__("json").loads(request.content) or {}
                )
                self._patch(case_id, body)
                return httpx.Response(204)
            record = next((case for case in self.cases if case["Id"] == case_id), None)
            if record is None:
                return httpx.Response(
                    404, json=[{"message": "not found", "errorCode": "NOT_FOUND"}]
                )
            return httpx.Response(200, json=record)
        if path.startswith("/services/data/v64.0/connect/conversation/"):
            conversation_id = unquote(
                path.split("/conversation/", 1)[1].split("/", 1)[0]
            )
            return httpx.Response(
                200, json={"conversationEntries": self.entries.get(conversation_id, [])}
            )
        if path.startswith("/services/data/v64.0/query/"):
            # nextRecordsUrl locator
            return self._page_for(path.rsplit("-", 1)[-1])
        return httpx.Response(
            404, json=[{"message": f"unexpected {path}", "errorCode": "NOT_FOUND"}]
        )

    def _patch(self, case_id: str, body: dict[str, Any]) -> None:
        self.last_patch = body
        self.last_patch_id = case_id
        for case in self.cases:
            if case["Id"] == case_id:
                case.update(body)
                if body.get("Status") == "Closed":
                    case["IsClosed"] = True
                    case["ClosedDate"] = "2026-01-04T09:00:00.000+0000"

    def _query(self, query: str, params: dict[str, list[str]]) -> httpx.Response:
        family = self._family(query)
        if family is None:
            return httpx.Response(
                400, json=[{"message": "unknown query", "errorCode": "MALFORMED_QUERY"}]
            )

        if family == "queues":
            return httpx.Response(
                200,
                json={
                    "totalSize": len(self.queues),
                    "done": True,
                    "records": self.queues,
                },
            )

        record_id = None
        if "WHERE Id = '" in query:
            record_id = query.split("WHERE Id = '", 1)[1].split("'", 1)[0]

        rows = {
            "cases": self.cases,
            "comments": self.comments,
            "attachments": self.attachments,
            "knowledge": self.knowledge,
            "messaging": self.messaging,
            "agent_work": self.agent_work,
        }[family]
        if record_id is not None:
            rows = [row for row in rows if row.get("Id") == record_id]

        if self.page_size is None or len(rows) <= self.page_size:
            return httpx.Response(
                200, json={"totalSize": len(rows), "done": True, "records": rows}
            )

        first = rows[: self.page_size]
        return httpx.Response(
            200,
            json={
                "totalSize": len(rows),
                "done": False,
                "records": first,
                "nextRecordsUrl": "/services/data/v64.0/query/01g000000000001-2000",
            },
        )

    def _page_for(self, _token: str) -> httpx.Response:
        assert self.page_size is not None
        rows = self.cases[self.page_size :]
        return httpx.Response(
            200, json={"totalSize": len(self.cases), "done": True, "records": rows}
        )

    # -- helpers -----------------------------------------------------

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def provider(self, base_url: str | None = INSTANCE) -> SalesforceProvider:
        return SalesforceProvider(CREDENTIAL, base_url, transport=self.transport)


def _run(awaitable):
    return asyncio.run(awaitable)


@pytest.fixture(autouse=True)
def _pin_api_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PM_GATEWAY_SALESFORCE_API_VERSION", "v64.0")


def test_instance_url_is_required() -> None:
    with pytest.raises(ValueError):
        SalesforceProvider(CREDENTIAL)


def test_empty_token_is_rejected() -> None:
    with pytest.raises(ValueError):
        SalesforceProvider("   ", INSTANCE)


def test_token_is_sent_as_bearer_on_the_versioned_path() -> None:
    fake = FakeSalesforce()
    _run(fake.provider().list_work_items("acme", "cases"))

    request = fake.requests[0]
    assert request["path"] == "/services/data/v64.0/query"
    assert request["authorization"] == f"Bearer {CREDENTIAL}"


def test_bearer_prefix_is_accepted() -> None:
    fake = FakeSalesforce()
    provider = SalesforceProvider(
        f"Bearer {CREDENTIAL}", INSTANCE, transport=fake.transport
    )
    _run(provider.list_work_items("acme", "cases"))
    assert fake.requests[0]["authorization"] == f"Bearer {CREDENTIAL}"


def test_list_projects_includes_record_types_queues_and_families() -> None:
    fake = FakeSalesforce()
    containers = _run(fake.provider().list_projects("acme"))

    ids = [container["id"] for container in containers]
    assert ids == [
        "cases",
        "case-record-type:Support",
        f"case-queue:{QUEUE['Id']}",
        "knowledge:en_US",
        "messaging",
        "agent-work",
    ]
    assert containers[1]["kind"] == "case-record-type"
    assert containers[0]["url"] == f"{INSTANCE}/lightning/o/Case/list"


def test_list_work_items_maps_cases() -> None:
    fake = FakeSalesforce()
    items = _run(fake.provider().list_work_items("acme", "cases"))

    item = items[0]
    assert item["id"] == CASE_ID
    assert item["identifier"] == "00001042"
    assert item["title"] == "Ship the Salesforce adapter"
    assert item["description"] == "Ships the integration."
    assert item["state"] == "In Progress"
    assert item["state_category"] == "started"
    assert item["priority"] == "High"
    assert item["priority_value"] == 2
    assert item["assignee"] == "Ada Lovelace"
    assert item["assignee_id"] == "005000000000001AAA"
    assert item["creator"] == "Grace Hopper"
    assert item["url"] == f"{INSTANCE}/lightning/r/Case/{CASE_ID}/view"
    assert item["project_id"] == "cases"
    assert item["provider"] == "salesforce"
    assert item["item_type"] == "case"
    assert item["custom_fields"]["Origin"] == "Web"
    assert item["custom_fields"]["RecordType"] == "Support"


def test_closed_cases_are_completed() -> None:
    fake = FakeSalesforce()
    items = _run(fake.provider().list_work_items("acme", "cases"))

    assert items[1]["state"] == "Closed"
    assert items[1]["state_category"] == "completed"
    assert items[1]["completed_at"].startswith("2026-01-03")


def test_record_type_container_filters_with_soql() -> None:
    fake = FakeSalesforce()
    _run(fake.provider().list_work_items("acme", "case-record-type:Support"))

    query = fake.requests[0]["query"]["q"][0]
    assert "FROM Case" in query
    assert "RecordType.DeveloperName = 'Support'" in query


def test_queue_container_filters_with_soql() -> None:
    fake = FakeSalesforce()
    _run(fake.provider().list_work_items("acme", f"case-queue:{QUEUE['Id']}"))

    query = fake.requests[0]["query"]["q"][0]
    assert f"OwnerId = '{QUEUE['Id']}'" in query


def test_pagination_follows_next_records_url() -> None:
    fake = FakeSalesforce()
    fake.page_size = 1
    items = _run(fake.provider().list_work_items("acme", "cases"))

    assert [item["id"] for item in items] == [CASE_ID, CASE_ID_2]
    assert fake.requests[1]["path"] == "/services/data/v64.0/query/01g000000000001-2000"


def test_listing_is_truncated_at_the_configured_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PM_GATEWAY_SALESFORCE_MAX_ITEMS", "1")
    fake = FakeSalesforce()
    items = _run(fake.provider().list_work_items("acme", "cases"))

    assert [item["id"] for item in items] == [CASE_ID]


def test_get_work_item_returns_case() -> None:
    fake = FakeSalesforce()
    item = _run(fake.provider().get_work_item("acme", "cases", CASE_ID))

    assert item["id"] == CASE_ID
    assert item["title"] == "Ship the Salesforce adapter"


def test_get_work_item_missing_raises_404() -> None:
    fake = FakeSalesforce()
    with pytest.raises(SalesforceAPIError) as exc:
        _run(
            fake.provider().get_work_item("acme", "cases", CASE_ID_2.replace("2", "9"))
        )

    assert exc.value.status_code == 404


def test_list_states_uses_the_status_picklist() -> None:
    fake = FakeSalesforce()
    states = _run(fake.provider().list_states("acme", "cases"))

    assert states == [
        {"id": "New", "name": "New", "group": "unstarted"},
        {"id": "In Progress", "name": "In Progress", "group": "started"},
        {"id": "Closed", "name": "Closed", "group": "completed"},
    ]


def test_describe_is_cached_within_the_adapter() -> None:
    fake = FakeSalesforce()
    provider = fake.provider()
    _run(provider.list_states("acme", "cases"))
    _run(provider.list_states("acme", "cases"))

    describes = [r for r in fake.requests if r["path"].endswith("/describe")]
    assert len(describes) == 1


def test_update_work_item_patches_the_case_status() -> None:
    fake = FakeSalesforce()
    updated = _run(
        fake.provider().update_work_item("acme", "cases", CASE_ID, {"state": "Closed"})
    )

    assert fake.last_patch == {"Status": "Closed"}
    assert fake.last_patch_id == CASE_ID
    assert updated["state"] == "Closed"
    assert updated["state_category"] == "completed"


def test_update_work_item_rejects_unknown_status() -> None:
    fake = FakeSalesforce()
    with pytest.raises(ValueError):
        _run(
            fake.provider().update_work_item(
                "acme", "cases", CASE_ID, {"state": "Nope"}
            )
        )


def test_non_case_families_are_read_only() -> None:
    fake = FakeSalesforce()
    fake.knowledge = [
        {
            "Id": "ka00000000000001AAA",
            "ArticleNumber": "000001",
            "Title": "Reset your password",
            "Summary": "Steps to reset.",
            "PublishStatus": "Online",
            "Language": "en_US",
            "IsLatestVersion": True,
            "LastPublishedDate": "2026-01-01T00:00:00.000+0000",
            "CreatedDate": "2025-12-01T00:00:00.000+0000",
            "LastModifiedDate": "2026-01-01T00:00:00.000+0000",
        }
    ]
    with pytest.raises(ValueError):
        _run(
            fake.provider().update_work_item(
                "acme", "knowledge:en_US", "ka00000000000001AAA", {"state": "Archived"}
            )
        )


def test_knowledge_items_are_mapped() -> None:
    fake = FakeSalesforce()
    fake.knowledge = [
        {
            "Id": "ka00000000000001AAA",
            "KnowledgeArticleId": "kA00000000000001AAA",
            "ArticleNumber": "000001",
            "Title": "Reset your password",
            "Summary": "Steps to reset.",
            "UrlName": "reset-password",
            "PublishStatus": "Online",
            "Language": "en_US",
            "IsLatestVersion": True,
            "LastPublishedDate": "2026-01-01T00:00:00.000+0000",
            "CreatedDate": "2025-12-01T00:00:00.000+0000",
            "LastModifiedDate": "2026-01-01T00:00:00.000+0000",
        }
    ]
    item = _run(fake.provider().list_work_items("acme", "knowledge:en_US"))[0]

    assert item["identifier"] == "000001"
    assert item["state"] == "Online"
    assert item["state_category"] == "completed"
    assert item["item_type"] == "knowledge-article"
    assert item["custom_fields"]["UrlName"] == "reset-password"


def test_messaging_and_agent_work_items_are_mapped() -> None:
    fake = FakeSalesforce()
    fake.messaging = [
        {
            "Id": "0Mw000000000001AAA",
            "Status": "Ended",
            "OwnerId": "005000000000001AAA",
            "Owner": {"Name": "Ada Lovelace"},
            "StartTime": "2026-01-01T09:00:00.000+0000",
            "EndTime": "2026-01-01T09:30:00.000+0000",
            "CreatedDate": "2026-01-01T09:00:00.000+0000",
            "LastModifiedDate": "2026-01-01T09:30:00.000+0000",
            "ConversationId": "0CQ000000000001AAA",
            "CaseId": CASE_ID,
        }
    ]
    fake.agent_work = [
        {
            "Id": "0Wa000000000001AAA",
            "Status": "Closed",
            "UserId": "005000000000001AAA",
            "User": {"Name": "Ada Lovelace"},
            "WorkItemId": CASE_ID,
            "ServiceChannelId": "0N9000000000001AAA",
            "RequestDateTime": "2026-01-01T08:00:00.000+0000",
            "CloseDateTime": "2026-01-01T08:30:00.000+0000",
            "CreatedDate": "2026-01-01T08:00:00.000+0000",
            "LastModifiedDate": "2026-01-01T08:30:00.000+0000",
        }
    ]

    session = _run(fake.provider().list_work_items("acme", "messaging"))[0]
    work = _run(fake.provider().list_work_items("acme", "agent-work"))[0]

    assert session["identifier"] == "0CQ000000000001AAA"
    assert session["state_category"] == "completed"
    assert session["item_type"] == "messaging-session"
    assert work["state_category"] == "completed"
    assert work["assignee"] == "Ada Lovelace"
    assert work["item_type"] == "agent-work"


def test_case_comments_are_mapped() -> None:
    fake = FakeSalesforce()
    fake.comments = [
        {
            "Id": "00a000000000001AAA",
            "ParentId": CASE_ID,
            "CommentBody": "Looking into it.",
            "CreatedById": "005000000000001AAA",
            "CreatedBy": {"Name": "Ada Lovelace"},
            "CreatedDate": "2026-01-01T12:00:00.000+0000",
            "LastModifiedDate": "2026-01-01T12:00:00.000+0000",
            "IsPublished": True,
        }
    ]
    comments = _run(fake.provider().list_comments("acme", "cases", CASE_ID))

    assert comments[0]["body"] == "Looking into it."
    assert comments[0]["author"]["display_name"] == "Ada Lovelace"
    assert comments[0]["created_at"].startswith("2026-01-01T12:00")


def test_messaging_comments_use_the_conversation_entries_api() -> None:
    fake = FakeSalesforce()
    fake.messaging = [
        {
            "Id": "0Mw000000000001AAA",
            "Status": "Active",
            "ConversationId": "0CQ000000000001AAA",
            "CreatedDate": "2026-01-01T09:00:00.000+0000",
        }
    ]
    fake.entries["0CQ000000000001AAA"] = [
        {
            "identifier": "entry-1",
            "text": "Hello, I need help.",
            "sender": {"displayName": "Customer", "role": "EndUser"},
            "clientTimestamp": "2026-01-01T09:01:00.000Z",
        }
    ]

    comments = _run(
        fake.provider().list_comments("acme", "messaging", "0Mw000000000001AAA")
    )

    assert comments[0]["body"] == "Hello, I need help."
    assert comments[0]["author"]["display_name"] == "Customer"


def test_attachments_are_mapped() -> None:
    fake = FakeSalesforce()
    fake.attachments = [
        {
            "ContentDocumentId": "069000000000001AAA",
            "ContentDocument": {
                "Title": "screenshot",
                "FileExtension": "png",
                "FileType": "PNG",
                "ContentSize": 2048,
                "CreatedDate": "2026-01-02T00:00:00.000+0000",
                "LastModifiedDate": "2026-01-02T00:00:00.000+0000",
                "LatestPublishedVersionId": "068000000000001AAA",
            },
        }
    ]
    attachments = _run(fake.provider().list_attachments("acme", "cases", CASE_ID))

    assert attachments[0]["name"] == "screenshot.png"
    assert attachments[0]["media_type"] == "PNG"
    assert attachments[0]["size_bytes"] == 2048
    assert attachments[0]["url"].endswith(
        "/ContentVersion/068000000000001AAA/VersionData"
    )


def test_api_errors_are_typed_and_redacted() -> None:
    fake = FakeSalesforce()
    fake.error_status = 400
    fake.error_body = [
        {"message": f"bad session {CREDENTIAL}", "errorCode": "INVALID_SESSION_ID"}
    ]

    with pytest.raises(SalesforceAPIError) as exc:
        _run(fake.provider().list_work_items("acme", "cases"))

    assert exc.value.status_code == 400
    assert exc.value.code == "INVALID_SESSION_ID"
    assert CREDENTIAL not in str(exc.value)
    assert "[redacted]" in str(exc.value)


def test_board_filters_are_rejected() -> None:
    fake = FakeSalesforce()
    with pytest.raises(ValueError):
        _run(fake.provider().list_work_items("acme", "cases", board_id="b"))


def test_injection_in_container_ids_is_rejected() -> None:
    fake = FakeSalesforce()
    for container in (
        "case-record-type:'; DROP TABLE",
        "case-queue:not-an-id",
        "nope:x",
    ):
        with pytest.raises(ValueError):
            _run(fake.provider().list_work_items("acme", container))


def test_normalized_items_project_onto_the_contract() -> None:
    from pm_gateway.adapters.serialization import as_work_item

    fake = FakeSalesforce()
    item = _run(fake.provider().get_work_item("acme", "cases", CASE_ID))
    projected = as_work_item(
        item,
        provider="salesforce",
        workspace_id="acme",
        container_id="cases",
        base_url=INSTANCE,
    ).to_dict()

    assert projected["source"]["provider"] == "salesforce"
    assert projected["source"]["resourceType"] == "case"
    assert projected["status"]["category"] == "started"
    assert str(projected["dates"]["startDate"]) == "2026-01-01"
    assert projected["url"] == f"{INSTANCE}/lightning/r/Case/{CASE_ID}/view"

    fake.knowledge = [
        {
            "Id": "ka00000000000001AAA",
            "ArticleNumber": "000001",
            "Title": "Reset your password",
            "PublishStatus": "Online",
            "Language": "en_US",
            "CreatedDate": "2025-12-01T00:00:00.000+0000",
            "LastModifiedDate": "2026-01-01T00:00:00.000+0000",
        }
    ]
    article = _run(fake.provider().list_work_items("acme", "knowledge:en_US"))[0]
    article_projected = as_work_item(
        article,
        provider="salesforce",
        workspace_id="acme",
        container_id="knowledge:en_US",
        base_url=INSTANCE,
    ).to_dict()
    assert article_projected["source"]["resourceType"] == "knowledge-article"


def test_agent_work_start_date_is_date_only() -> None:
    fake = FakeSalesforce()
    fake.agent_work = [
        {
            "Id": "0Wa000000000001AAA",
            "Status": "Assigned",
            "UserId": "005000000000001AAA",
            "WorkItemId": CASE_ID,
            "RequestDateTime": "2026-01-01T08:00:00.000+0000",
            "CreatedDate": "2026-01-01T08:00:00.000+0000",
            "LastModifiedDate": "2026-01-01T08:00:00.000+0000",
        }
    ]
    item = _run(fake.provider().list_work_items("acme", "agent-work"))[0]

    assert item["start_date"] == "2026-01-01"
    assert item["state_category"] == "started"


def test_invalidate_closes_the_client() -> None:
    fake = FakeSalesforce()
    provider = fake.provider()
    _run(provider.list_work_items("acme", "cases"))
    assert provider._client is not None
    _run(provider.invalidate())
    assert provider._client is None
