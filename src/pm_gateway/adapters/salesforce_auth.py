"""Salesforce credential parsing and OAuth 2.0 token acquisition.

The gateway is stateless: credentials arrive with each call and are never
persisted. Three credential shapes are accepted in ``X-PM-Provider-Credential``:

``<access token>``
    A short-lived OAuth access token the caller already obtained.
``client_credentials:<client_id>:<client_secret>``
    OAuth 2.0 client credentials flow, exchanged against the org's token
    endpoint. This is the recommended headless flow for External Client Apps.
``jwt:<consumer_key>:<username>:<private_key>``
    OAuth 2.0 JWT bearer flow. The private key is a PEM block or its base64
    encoding (PEM cannot travel in an HTTP header because of the newlines).

Tokens acquired by the gateway are cached for the lifetime of one adapter
instance (one gateway request), matching the Microsoft Planner adapter.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
import jwt

Flow = Literal["token", "client_credentials", "jwt"]

OAUTH_ENDPOINT_PATH = "/services/oauth2/token"
JWT_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:jwt-bearer"

_DEFAULT_LIFETIME_SECONDS = 3600.0
_EXPIRY_SKEW_SECONDS = 60.0
_MIN_LIFETIME_SECONDS = 30.0
_JWT_ASSERTION_LIFETIME_SECONDS = 180
_SANDBOX_HOST_MARKERS = (".sandbox.", ".scratch.")


class SalesforceAuthError(RuntimeError):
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


@dataclass(frozen=True, slots=True)
class SalesforceCredential:
    flow: Flow
    secrets: tuple[str, ...]
    token: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    consumer_key: str | None = None
    username: str | None = None
    private_key: str | None = None

    @property
    def refreshable(self) -> bool:
        """Whether the credential can mint a new access token on demand."""
        return self.flow != "token"


def parse_credential(value: str) -> SalesforceCredential:
    text = (value or "").strip()
    if not text:
        raise ValueError(
            "A Salesforce credential is required: an OAuth access token, "
            "client_credentials:<client_id>:<client_secret>, or "
            "jwt:<consumer_key>:<username>:<private_key>."
        )

    lowered = text.lower()
    if lowered.startswith("client_credentials:"):
        parts = text.split(":", 2)
        client_id = parts[1].strip() if len(parts) > 1 else ""
        client_secret = parts[2].strip() if len(parts) > 2 else ""
        if not client_id or not client_secret:
            raise ValueError(
                "Salesforce client credentials must be "
                "client_credentials:<client_id>:<client_secret>."
            )
        return SalesforceCredential(
            "client_credentials",
            (client_secret, text),
            client_id=client_id,
            client_secret=client_secret,
        )

    if lowered.startswith("jwt:"):
        parts = text.split(":", 3)
        if len(parts) != 4 or not all(part.strip() for part in parts[1:]):
            raise ValueError(
                "Salesforce JWT credentials must be "
                "jwt:<consumer_key>:<username>:<private_key>."
            )
        consumer_key, username, encoded_key = (part.strip() for part in parts[1:])
        private_key = _decode_private_key(encoded_key)
        return SalesforceCredential(
            "jwt",
            (private_key, text),
            consumer_key=consumer_key,
            username=username,
            private_key=private_key,
        )

    if lowered.startswith("bearer "):
        text = text[7:].strip()
        if not text:
            raise ValueError("A Salesforce access token is required.")
    return SalesforceCredential("token", (text,), token=text)


def _decode_private_key(value: str) -> str:
    text = value.strip()
    if "BEGIN" in text:
        text = text.replace("\\n", "\n")
    else:
        compact = "".join(text.split())
        padded = compact + "=" * (-len(compact) % 4)
        try:
            decoded = base64.b64decode(padded, validate=True)
        except (binascii.Error, ValueError):
            try:
                decoded = base64.urlsafe_b64decode(padded)
            except (binascii.Error, ValueError) as exc:
                raise ValueError(
                    "The Salesforce JWT private key must be a PEM block or its "
                    "base64 encoding."
                ) from exc
        try:
            text = decoded.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("The Salesforce JWT private key is not a PEM block.") from exc

    if "BEGIN" not in text or "PRIVATE KEY" not in text:
        raise ValueError("The Salesforce JWT private key is not a PEM private key.")
    return text


def jwt_audience(origin: str) -> str:
    """Return the JWT ``aud`` claim for the instance URL.

    Salesforce accepts the login/test login servers or the My Domain URL.
    Sandboxes and scratch orgs authenticate against ``test.salesforce.com``.
    ``PM_GATEWAY_SALESFORCE_JWT_AUDIENCE`` overrides the derived value.
    """
    override = os.getenv("PM_GATEWAY_SALESFORCE_JWT_AUDIENCE", "").strip()
    if override:
        return override
    host = (urlsplit(origin).hostname or "").lower()
    if any(marker in host for marker in _SANDBOX_HOST_MARKERS):
        return "https://test.salesforce.com"
    return "https://login.salesforce.com"


class SalesforceTokenSource:
    """Mint and cache one access token for one adapter instance."""

    def __init__(
        self,
        credential: SalesforceCredential,
        *,
        origin: str,
        redact: Callable[[str], str] | None = None,
    ) -> None:
        self._credential = credential
        self._origin = origin
        self._redact = redact or (lambda value: value)
        self._token: str | None = credential.token
        self._expires_at = float("inf") if credential.token else 0.0
        self._lock = asyncio.Lock()

    @property
    def refreshable(self) -> bool:
        return self._credential.refreshable

    def reset(self) -> None:
        self._token = None
        self._expires_at = 0.0

    async def token(self, client: httpx.AsyncClient) -> str:
        if self._token is not None and time.monotonic() < self._expires_at:
            return self._token
        async with self._lock:
            if self._token is not None and time.monotonic() < self._expires_at:
                return self._token
            return await self._exchange(client)

    async def refresh(self, client: httpx.AsyncClient) -> str:
        async with self._lock:
            self.reset()
            return await self._exchange(client)

    async def _exchange(self, client: httpx.AsyncClient) -> str:
        data, headers = self._token_request()
        try:
            response = await client.post(
                f"{self._origin}{OAUTH_ENDPOINT_PATH}", data=data, headers=headers
            )
        except httpx.HTTPError as exc:
            raise SalesforceAuthError("The Salesforce token request failed.") from exc

        payload: Any = None
        try:
            payload = response.json()
        except ValueError:
            payload = None

        if response.status_code >= 400:
            error, description = _auth_error_details(payload)
            message = description or error
            raise SalesforceAuthError(
                f"Salesforce authentication failed: {self._redact(message)}"
                if message
                else f"Salesforce authentication failed with HTTP {response.status_code}.",
                status_code=response.status_code,
                code=error,
            )

        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not token:
            raise SalesforceAuthError(
                "Salesforce returned no access token.", status_code=response.status_code
            )
        self._token = str(token)
        self._expires_at = time.monotonic() + _token_lifetime(payload)
        return self._token

    def _token_request(self) -> tuple[dict[str, str], dict[str, str]]:
        credential = self._credential
        if credential.flow == "client_credentials":
            basic = base64.b64encode(
                f"{credential.client_id}:{credential.client_secret}".encode()
            ).decode("ascii")
            return (
                {"grant_type": "client_credentials"},
                {"Authorization": f"Basic {basic}", "Accept": "application/json"},
            )

        assertion = jwt.encode(
            {
                "iss": credential.consumer_key,
                "sub": credential.username,
                "aud": jwt_audience(self._origin),
                "exp": int(time.time()) + _JWT_ASSERTION_LIFETIME_SECONDS,
            },
            credential.private_key or "",
            algorithm="RS256",
        )
        return (
            {"grant_type": JWT_GRANT_TYPE, "assertion": assertion},
            {"Accept": "application/json"},
        )


def _auth_error_details(payload: Any) -> tuple[str | None, str | None]:
    if not isinstance(payload, dict):
        return None, None
    error = payload.get("error") or payload.get("errorCode")
    description = payload.get("error_description") or payload.get("message")
    return (
        str(error) if error else None,
        str(description) if description else None,
    )


def _token_lifetime(payload: Any) -> float:
    raw = payload.get("expires_in") if isinstance(payload, dict) else None
    try:
        lifetime = float(raw)
    except (TypeError, ValueError):
        lifetime = _DEFAULT_LIFETIME_SECONDS
    return max(_MIN_LIFETIME_SECONDS, lifetime - _EXPIRY_SKEW_SECONDS)
