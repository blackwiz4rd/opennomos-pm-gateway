"""Cross-validate the httpx Salesforce adapter against ``simple-salesforce``.

The gateway deliberately does not depend on a Salesforce SDK, so this test runs
both clients against the same local HTTPS endpoint and asserts that they agree
on request shape, pagination, field values, describe output and update bodies.

Only the data plane is compared. ``simple-salesforce`` hardcodes its OAuth token
URL as ``https://{domain}.salesforce.com/services/oauth2/token``, so it cannot be
pointed at the local endpoint; the client-credentials and JWT bearer flows are
covered by ``test_salesforce_auth.py`` instead.

``simple-salesforce`` is a development dependency only; the test is skipped when
it is not installed.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import ssl
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

salesforce_sdk = pytest.importorskip("simple_salesforce")
cryptography = pytest.importorskip("cryptography")

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from pm_gateway.adapters.salesforce import SalesforceProvider

TOKEN = "parity-access-token"
API_VERSION = "64.0"
CASE_A = {
    "attributes": {
        "type": "Case",
        "url": "/services/data/v64.0/sobjects/Case/500000000000001AAA",
    },
    "Id": "500000000000001AAA",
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
    "RecordTypeId": "012000000000001AAA",
    "RecordType": {"attributes": {"type": "RecordType"}, "DeveloperName": "Support"},
}
CASE_B = {
    **CASE_A,
    "Id": "500000000000002AAA",
    "CaseNumber": "00001043",
    "Subject": "Closed case",
    "Status": "Closed",
    "IsClosed": True,
    "ClosedDate": "2026-01-03T09:00:00.000+0000",
}
CASE_FIELDS = [
    "Id",
    "CaseNumber",
    "Subject",
    "Description",
    "Status",
    "Priority",
    "OwnerId",
    "Owner",
    "CreatedById",
    "CreatedBy",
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
    "RecordType",
]
DESCRIBE = {
    "name": "Case",
    "fields": [
        (
            {
                "name": "Status",
                "type": "picklist",
                "picklistValues": [
                    {"value": "New", "label": "New", "active": True},
                    {"value": "In Progress", "label": "In Progress", "active": True},
                    {"value": "Closed", "label": "Closed", "active": True},
                ],
            }
            if name == "Status"
            else {"name": name, "type": "string"}
        )
        for name in CASE_FIELDS
    ],
    "recordTypeInfos": [
        {
            "recordTypeId": "012000000000001AAA",
            "name": "Support",
            "developerName": "Support",
            "active": True,
            "available": True,
        }
    ],
}


class _State:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.patches: list[dict[str, Any]] = []


class _Handler(BaseHTTPRequestHandler):
    server_version = "FakeSalesforce/1.0"
    server: _Server

    def log_message(self, *_args: Any) -> None:
        return

    # -- helpers -----------------------------------------------------

    def _send(self, status: int, payload: Any | None = None) -> None:
        body = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _record(self, method: str) -> None:
        parts = urlsplit(self.path)
        self.server.state.requests.append(
            {
                "method": method,
                "path": parts.path,
                "query": parse_qs(parts.query),
                "authorization": self.headers.get("Authorization"),
            }
        )

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length))
        except ValueError:
            return {}

    def _query(self, soql: str) -> Any:
        if "FROM Case" not in soql:
            return {"totalSize": 0, "done": True, "records": []}
        if "WHERE Id = '" in soql:
            record_id = soql.split("WHERE Id = '", 1)[1].split("'", 1)[0]
            for record in (CASE_A, CASE_B):
                if record["Id"] == record_id:
                    return {"totalSize": 1, "done": True, "records": [record]}
            return {"totalSize": 0, "done": True, "records": []}
        return {
            "totalSize": 2,
            "done": False,
            "records": [CASE_A],
            "nextRecordsUrl": "/services/data/v64.0/query/01g000000000001-2000",
        }

    # -- HTTP verbs --------------------------------------------------

    def do_GET(self) -> None:
        self._record("GET")
        parts = urlsplit(self.path)
        path, query = parts.path, parse_qs(parts.query)
        path = path.rstrip("/")
        if path == f"/services/data/v{API_VERSION}/query":
            self._send(200, self._query(query.get("q", [""])[0]))
            return
        if path == f"/services/data/v{API_VERSION}/query/01g000000000001-2000":
            self._send(200, {"totalSize": 2, "done": True, "records": [CASE_B]})
            return
        if path == f"/services/data/v{API_VERSION}/sobjects/Case/describe":
            self._send(200, DESCRIBE)
            return
        prefix = f"/services/data/v{API_VERSION}/sobjects/Case/"
        if path.startswith(prefix):
            record_id = path[len(prefix) :]
            for record in (CASE_A, CASE_B):
                if record["Id"] == record_id:
                    self._send(200, record)
                    return
        self._send(404, [{"message": f"unexpected {path}", "errorCode": "NOT_FOUND"}])

    def do_PATCH(self) -> None:
        self._record("PATCH")
        parts = urlsplit(self.path)
        body = self._body()
        self.server.state.patches.append({"path": parts.path, "body": body})
        if parts.path.startswith(f"/services/data/v{API_VERSION}/sobjects/Case/"):
            self._send(204)
            return
        self._send(404, [{"message": "not found", "errorCode": "NOT_FOUND"}])


class _Server(ThreadingHTTPServer):
    state: _State
    daemon_threads = True


def _write_certificate(directory: Path) -> tuple[Path, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "cert.pem"
    key_path = directory / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Any:
    state = _State()
    httpd = _Server(("127.0.0.1", 0), _Handler)
    httpd.state = state

    cert_path, key_path = _write_certificate(tmp_path_factory.mktemp("salesforce-tls"))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=cert_path, keyfile=key_path)
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)

    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd, state
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.fixture()
def clients(server: Any, monkeypatch: pytest.MonkeyPatch):
    httpd, state = server
    monkeypatch.setenv("PM_GATEWAY_SALESFORCE_API_VERSION", f"v{API_VERSION}")
    monkeypatch.delenv("PM_GATEWAY_SALESFORCE_MAX_ITEMS", raising=False)
    state.requests.clear()
    state.patches.clear()

    base = f"https://127.0.0.1:{httpd.server_address[1]}"
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    session = __import__("requests").Session()
    session.verify = False
    session.trust_env = False
    sdk = salesforce_sdk.Salesforce(
        instance_url=base,
        session_id=TOKEN,
        version=API_VERSION,
        session=session,
    )
    provider = SalesforceProvider(
        TOKEN,
        base,
        transport=httpx.AsyncHTTPTransport(verify=False),
    )
    return sdk, provider, state, base


def _run(awaitable):
    return asyncio.run(awaitable)


def _assert_items_match(records, items) -> None:
    assert [item["id"] for item in items] == [record["Id"] for record in records]
    assert [item["identifier"] for item in items] == [
        record["CaseNumber"] for record in records
    ]
    assert [item["title"] for item in items] == [
        record["Subject"] for record in records
    ]
    assert [item["state"] for item in items] == [record["Status"] for record in records]
    assert [item["priority"] for item in items] == [
        record["Priority"] for record in records
    ]
    assert [item["assignee_id"] for item in items] == [
        record["OwnerId"] for record in records
    ]


def test_query_and_pagination_match(clients) -> None:
    sdk, provider, state, _ = clients

    sdk_records = sdk.query_all(
        "SELECT Id, CaseNumber, Subject, Status, Priority, OwnerId, IsClosed FROM Case"
    )["records"]
    items = _run(provider.list_work_items("acme", "cases"))

    _assert_items_match(sdk_records, items)
    assert [item["state_category"] for item in items] == ["started", "completed"]

    # Both clients followed the same nextRecordsUrl cursor to reach page two.
    assert len(sdk_records) == 2
    assert any(
        request["path"].endswith("/query/01g000000000001-2000")
        for request in state.requests
    )


def test_parity_harness_detects_divergence(clients, monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: the comparison must fail when the adapter drifts."""
    sdk, provider, _, _ = clients
    records = sdk.query_all("SELECT Id, CaseNumber, Subject, Status FROM Case")["records"]

    original = SalesforceProvider._case_to_dict

    def broken(self, record, container):
        item = original(self, record, container)
        item["title"] = "diverged"
        return item

    monkeypatch.setattr(SalesforceProvider, "_case_to_dict", broken)
    items = _run(provider.list_work_items("acme", "cases"))

    with pytest.raises(AssertionError):
        _assert_items_match(records, items)


def test_single_page_result_matches_query(
    clients, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, provider, _, _ = clients
    monkeypatch.setenv("PM_GATEWAY_SALESFORCE_MAX_ITEMS", "1")

    page = sdk.query(
        "SELECT Id, CaseNumber, Subject, Status, Priority, OwnerId, IsClosed FROM Case"
    )
    items = _run(provider.list_work_items("acme", "cases"))

    assert page["done"] is False
    assert len(items) == 1
    assert items[0]["id"] == page["records"][0]["Id"]
    assert items[0]["title"] == page["records"][0]["Subject"]


def test_get_matches_simple_salesforce(clients) -> None:
    sdk, provider, _, _ = clients

    sdk_record = sdk.Case.get(CASE_A["Id"])
    item = _run(provider.get_work_item("acme", "cases", CASE_A["Id"]))

    assert item["id"] == sdk_record["Id"]
    assert item["identifier"] == sdk_record["CaseNumber"]
    assert item["title"] == sdk_record["Subject"]
    assert item["state"] == sdk_record["Status"]
    assert item["priority"] == sdk_record["Priority"]
    assert item["assignee_id"] == sdk_record["OwnerId"]
    assert item["url"].endswith(f"/lightning/r/Case/{CASE_A['Id']}/view")


def test_describe_statuses_match(clients) -> None:
    sdk, provider, _, _ = clients

    status_field = next(
        field for field in sdk.Case.describe()["fields"] if field["name"] == "Status"
    )
    expected = [
        {"id": value["value"], "name": value.get("label") or value["value"]}
        for value in status_field["picklistValues"]
        if value.get("active", True)
    ]
    states = _run(provider.list_states("acme", "cases"))

    assert [{"id": state["id"], "name": state["name"]} for state in states] == expected


def test_update_sends_the_same_patch_body(clients) -> None:
    sdk, provider, state, _ = clients

    sdk.Case.update(CASE_A["Id"], {"Status": "Closed"})
    sdk_patch = state.patches[-1]

    _run(provider.update_work_item("acme", "cases", CASE_A["Id"], {"state": "Closed"}))
    gateway_patch = state.patches[-1]

    assert gateway_patch["path"] == sdk_patch["path"]
    assert gateway_patch["body"] == sdk_patch["body"] == {"Status": "Closed"}


def test_requested_fields_exist_in_the_described_schema(clients) -> None:
    sdk, provider, state, _ = clients

    _run(provider.list_work_items("acme", "cases"))

    request = next(
        request
        for request in state.requests
        if request["path"].rstrip("/").endswith("/query")
    )
    soql = request["query"]["q"][0]
    selected = [
        field.strip()
        for field in soql.split("SELECT ", 1)[1].split(" FROM ", 1)[0].split(",")
    ]
    described = {field["name"] for field in sdk.Case.describe()["fields"]}

    assert selected
    for field in selected:
        root = field.split(".", 1)[0]
        assert root in described, f"{field} is not a Case field"


def test_both_clients_use_the_bearer_token_and_versioned_paths(clients) -> None:
    sdk, provider, state, _ = clients

    sdk.query(
        "SELECT Id, CaseNumber, Subject, Status, Priority, OwnerId, IsClosed FROM Case"
    )
    _run(provider.list_work_items("acme", "cases"))

    assert state.requests
    assert all(
        request["authorization"] == f"Bearer {TOKEN}" for request in state.requests
    )
    assert all(
        request["path"].startswith(f"/services/data/v{API_VERSION}/")
        for request in state.requests
    )
