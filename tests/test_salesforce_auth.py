from __future__ import annotations

import asyncio
import base64
import time
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from pm_gateway.adapters.salesforce import SalesforceAPIError, SalesforceProvider
from pm_gateway.adapters.salesforce_auth import (
    SalesforceAuthError,
    jwt_audience,
    parse_credential,
)

INSTANCE = "https://acme.my.salesforce.com"
TOKEN_PATH = "/services/oauth2/token"
QUERY_PATH = "/services/data/v64.0/query"


def _run(awaitable):
    return asyncio.run(awaitable)


@pytest.fixture(autouse=True)
def _pin_api_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PM_GATEWAY_SALESFORCE_API_VERSION", "v64.0")
    monkeypatch.delenv("PM_GATEWAY_SALESFORCE_JWT_AUDIENCE", raising=False)


# ── credential parsing ────────────────────────────────────────────────


def test_raw_access_token_is_the_default_flow() -> None:
    credential = parse_credential("00Dxx0000001!AQ4AQsecret")

    assert credential.flow == "token"
    assert credential.token == "00Dxx0000001!AQ4AQsecret"
    assert credential.refreshable is False


def test_bearer_prefix_is_tolerated() -> None:
    credential = parse_credential("  Bearer 00Dxx!token  ")

    assert credential.flow == "token"
    assert credential.token == "00Dxx!token"


def test_client_credentials_are_parsed() -> None:
    credential = parse_credential("client_credentials:3MVG9.abc:sup3rSecret")

    assert credential.flow == "client_credentials"
    assert credential.client_id == "3MVG9.abc"
    assert credential.client_secret == "sup3rSecret"
    assert credential.refreshable is True
    assert "sup3rSecret" in credential.secrets


def test_client_secret_may_contain_colons() -> None:
    credential = parse_credential("client_credentials:id:pa:ss:word")

    assert credential.client_secret == "pa:ss:word"


def test_jwt_credential_accepts_a_base64_pem(private_key_pem: str) -> None:
    encoded = base64.b64encode(private_key_pem.encode()).decode()

    credential = parse_credential(f"jwt:3MVGkey:agent@example.com:{encoded}")

    assert credential.flow == "jwt"
    assert credential.consumer_key == "3MVGkey"
    assert credential.username == "agent@example.com"
    assert credential.private_key == private_key_pem
    assert credential.refreshable is True


def test_jwt_credential_accepts_escaped_newlines(private_key_pem: str) -> None:
    escaped = private_key_pem.replace("\n", "\\n")

    credential = parse_credential(f"jwt:3MVGkey:agent@example.com:{escaped}")

    assert credential.private_key == private_key_pem


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "client_credentials:only-an-id",
        "client_credentials::secret",
        "jwt:key:user",
        "jwt:key:user:not-a-key",
        "jwt::user:a2V5",
    ],
)
def test_invalid_credentials_are_rejected(value: str) -> None:
    with pytest.raises(ValueError):
        parse_credential(value)


def test_base64_payload_that_is_not_a_pem_is_rejected() -> None:
    encoded = base64.b64encode(b"hello world").decode()

    with pytest.raises(ValueError):
        parse_credential(f"jwt:key:user:{encoded}")


# ── transport fixtures ────────────────────────────────────────────────


class FakeSalesforce:
    def __init__(self) -> None:
        self.token_requests: list[dict[str, Any]] = []
        self.api_requests: list[dict[str, Any]] = []
        self.token_status = 200
        self.token_payload: dict[str, Any] = {
            "access_token": "EXCHANGED-TOKEN",
            "instance_url": INSTANCE,
            "token_type": "Bearer",
        }
        self.api_statuses: list[int] = [200]
        self.api_payload: Any = {"totalSize": 0, "done": True, "records": []}
        self.api_error: Any = [
            {"message": "bad session", "errorCode": "INVALID_SESSION_ID"}
        ]

    def _next_api_status(self) -> int:
        if len(self.api_statuses) > 1:
            return self.api_statuses.pop(0)
        return self.api_statuses[0]

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATH:
            self.token_requests.append(
                {
                    "method": request.method,
                    "authorization": request.headers.get("authorization"),
                    "content_type": request.headers.get("content-type"),
                    "body": parse_qs(request.content.decode()),
                }
            )
            return httpx.Response(self.token_status, json=self.token_payload)

        self.api_requests.append(
            {
                "path": request.url.path,
                "authorization": request.headers.get("authorization"),
            }
        )
        status = self._next_api_status()
        if status >= 400:
            return httpx.Response(status, json=self.api_error)
        return httpx.Response(200, json=self.api_payload)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def provider(self, credential: str, base_url: str = INSTANCE) -> SalesforceProvider:
        return SalesforceProvider(credential, base_url, transport=self.transport)


# ── client credentials ────────────────────────────────────────────────


def test_client_credentials_exchange_uses_basic_auth_and_bearer() -> None:
    fake = FakeSalesforce()
    provider = fake.provider("client_credentials:my-client-id:my-client-secret")

    _run(provider.list_work_items("acme", "cases"))

    assert len(fake.token_requests) == 1
    token_request = fake.token_requests[0]
    assert token_request["method"] == "POST"
    assert token_request["body"] == {"grant_type": ["client_credentials"]}
    assert token_request["content_type"].startswith("application/x-www-form-urlencoded")
    scheme, encoded = token_request["authorization"].split(" ", 1)
    assert scheme == "Basic"
    assert base64.b64decode(encoded).decode() == "my-client-id:my-client-secret"

    assert fake.api_requests[0]["authorization"] == "Bearer EXCHANGED-TOKEN"


def test_client_credentials_token_is_cached_within_one_adapter() -> None:
    fake = FakeSalesforce()
    provider = fake.provider("client_credentials:id:secret")

    _run(provider.list_work_items("acme", "cases"))
    _run(provider.list_work_items("acme", "cases"))

    assert len(fake.token_requests) == 1
    assert len(fake.api_requests) == 2


def test_client_credentials_re_exchanges_once_on_401() -> None:
    fake = FakeSalesforce()
    fake.api_statuses = [401, 200]
    provider = fake.provider("client_credentials:id:secret")

    _run(provider.list_work_items("acme", "cases"))

    assert len(fake.token_requests) == 2
    assert len(fake.api_requests) == 2


def test_raw_token_is_not_refreshed_on_401() -> None:
    fake = FakeSalesforce()
    fake.api_statuses = [401]
    provider = fake.provider("00Dxx!static-token")

    with pytest.raises(SalesforceAPIError) as exc:
        _run(provider.list_work_items("acme", "cases"))

    assert exc.value.status_code == 401
    assert fake.token_requests == []
    assert len(fake.api_requests) == 1


def test_client_credentials_failure_is_typed_and_redacted() -> None:
    fake = FakeSalesforce()
    fake.token_status = 400
    fake.token_payload = {
        "error": "invalid_client",
        "error_description": "bad secret my-client-secret",
    }
    provider = fake.provider("client_credentials:id:my-client-secret")

    with pytest.raises(SalesforceAPIError) as exc:
        _run(provider.list_work_items("acme", "cases"))

    assert exc.value.status_code == 400
    assert exc.value.code == "invalid_client"
    assert "my-client-secret" not in str(exc.value)
    assert "[redacted]" in str(exc.value)


# ── JWT bearer ────────────────────────────────────────────────────────


def test_jwt_bearer_signs_an_rs256_assertion(
    private_key_pem: str, public_key_pem: str
) -> None:
    fake = FakeSalesforce()
    encoded = base64.b64encode(private_key_pem.encode()).decode()
    provider = fake.provider(f"jwt:3MVGconsumerkey:agent@example.com:{encoded}")

    _run(provider.list_work_items("acme", "cases"))

    assert len(fake.token_requests) == 1
    body = fake.token_requests[0]["body"]
    assert body["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
    claims = jwt.decode(
        body["assertion"][0],
        public_key_pem,
        algorithms=["RS256"],
        audience="https://login.salesforce.com",
    )
    assert claims["iss"] == "3MVGconsumerkey"
    assert claims["sub"] == "agent@example.com"
    assert claims["aud"] == "https://login.salesforce.com"
    assert claims["exp"] > int(time.time())
    assert fake.api_requests[0]["authorization"] == "Bearer EXCHANGED-TOKEN"


def test_jwt_bearer_is_not_basic_auth(private_key_pem: str) -> None:
    fake = FakeSalesforce()
    encoded = base64.b64encode(private_key_pem.encode()).decode()
    provider = fake.provider(f"jwt:key:user:{encoded}")

    _run(provider.list_work_items("acme", "cases"))

    assert fake.token_requests[0]["authorization"] is None


def test_jwt_audience_follows_the_instance_host() -> None:
    assert jwt_audience("https://acme.my.salesforce.com") == (
        "https://login.salesforce.com"
    )
    assert jwt_audience("https://acme--dev.sandbox.my.salesforce.com") == (
        "https://test.salesforce.com"
    )
    assert jwt_audience("https://acme.scratch.my.salesforce.com") == (
        "https://test.salesforce.com"
    )


def test_jwt_audience_can_be_overridden(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "PM_GATEWAY_SALESFORCE_JWT_AUDIENCE", "https://custom.example.test"
    )

    assert jwt_audience(INSTANCE) == "https://custom.example.test"


# ── shared behaviour ──────────────────────────────────────────────────


def test_api_errors_redact_the_exchanged_token() -> None:
    fake = FakeSalesforce()
    fake.api_statuses = [400]
    fake.api_error = [
        {
            "message": "session EXCHANGED-TOKEN was rejected",
            "errorCode": "INVALID_SESSION_ID",
        }
    ]
    provider = fake.provider("client_credentials:id:secret")

    with pytest.raises(SalesforceAPIError) as exc:
        _run(provider.list_work_items("acme", "cases"))

    assert "EXCHANGED-TOKEN" not in str(exc.value)
    assert "[redacted]" in str(exc.value)


def test_jwt_assertion_uses_the_test_audience_for_sandboxes(
    private_key_pem: str, public_key_pem: str
) -> None:
    fake = FakeSalesforce()
    encoded = base64.b64encode(private_key_pem.encode()).decode()
    provider = fake.provider(
        f"jwt:3MVGkey:agent@example.com:{encoded}",
        base_url="https://acme--dev.sandbox.my.salesforce.com",
    )

    _run(provider.list_work_items("acme", "cases"))

    claims = jwt.decode(
        fake.token_requests[0]["body"]["assertion"][0],
        public_key_pem,
        algorithms=["RS256"],
        audience="https://test.salesforce.com",
    )
    assert claims["aud"] == "https://test.salesforce.com"


def test_invalidate_clears_the_exchanged_token() -> None:
    fake = FakeSalesforce()
    provider = fake.provider("client_credentials:id:secret")

    _run(provider.list_work_items("acme", "cases"))
    _run(provider.invalidate())
    _run(provider.list_work_items("acme", "cases"))

    assert len(fake.token_requests) == 2


@pytest.fixture(scope="module")
def key_pair() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return private_pem, public_pem


@pytest.fixture()
def private_key_pem(key_pair: tuple[str, str]) -> str:
    return key_pair[0]


@pytest.fixture()
def public_key_pem(key_pair: tuple[str, str]) -> str:
    return key_pair[1]


def test_auth_error_carries_status_and_code() -> None:
    error = SalesforceAuthError("nope", status_code=401, code="invalid_grant")

    assert error.status_code == 401
    assert error.code == "invalid_grant"


def test_json_token_payload_without_access_token_is_rejected() -> None:
    fake = FakeSalesforce()
    fake.token_payload = {"instance_url": INSTANCE}
    provider = fake.provider("client_credentials:id:secret")

    with pytest.raises(SalesforceAPIError) as exc:
        _run(provider.list_work_items("acme", "cases"))

    assert "no access token" in str(exc.value)
