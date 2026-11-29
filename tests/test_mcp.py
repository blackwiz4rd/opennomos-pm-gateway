"""Tests for the MCP transport of the PM interoperability API."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException

from pm_gateway import mcp
from pm_gateway.impl import provider_api
from pm_gateway.sdk import Operation, PMGateway, Provider


def test_all_operations_exposed_as_tools() -> None:
    assert mcp.TOOL_NAMES == tuple(operation.value for operation in Operation)
    specs = mcp.get_operation_specs()
    assert len(specs) == 15
    assert {spec.tool_name for spec in specs} == set(mcp.TOOL_NAMES)


def test_generated_parameters_are_exposed_but_headers_are_not() -> None:
    specs = {spec.tool_name: spec for spec in mcp.get_operation_specs()}
    list_spec = specs["list_work_items"]
    names = {parameter["name"] for parameter in list_spec.parameters}
    assert {"workspaceId", "containerId", "limit", "query"} <= names
    assert not names & {
        "x_pm_provider",
        "x_pm_provider_credential",
        "x_pm_provider_base_url",
        "x_pm_provider_mode",
    }
    schema = list_spec.input_schema()
    assert schema["required"][:2] == ["provider", "credential"]
    assert {"workspaceId", "containerId"} <= set(schema["required"])
    assert schema["properties"]["limit"]["type"] == "integer"


@pytest.mark.asyncio
async def test_build_server_registers_every_operation() -> None:
    pytest.importorskip("mcp")
    server = mcp.build_server(gateway=PMGateway())
    tools = await server.list_tools()
    assert {tool.name for tool in tools} == set(mcp.TOOL_NAMES)


@pytest.mark.asyncio
async def test_tool_call_passes_credential_per_call_and_serializes_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("mcp")
    seen: dict[str, object] = {}

    class FakeCapabilities:
        def to_dict(self) -> dict[str, object]:
            return {"version": "0.1", "operations": ["get_capabilities"]}

    async def fake_execute(operation, *, provider, credential, base_url, mode, **params):
        seen.update(
            operation=operation,
            provider=provider,
            credential=credential,
            base_url=base_url,
            mode=mode,
            params=params,
        )
        return FakeCapabilities()

    gateway = PMGateway()
    monkeypatch.setattr(gateway, "execute", fake_execute)
    server = mcp.build_server(gateway=gateway)
    result = await server.call_tool(
        "get_capabilities",
        {"provider": "plane", "credential": "one-time-secret"},
    )
    assert '"version": "0.1"' in result.content[0].text
    assert seen["operation"] == Operation.GET_CAPABILITIES
    assert seen["provider"] == Provider.PLANE
    assert seen["credential"] == "one-time-secret"
    assert seen["base_url"] is None
    assert seen["params"] == {}


@pytest.mark.asyncio
async def test_tool_call_uses_generated_parameter_names() -> None:
    pytest.importorskip("mcp")
    seen: dict[str, object] = {}

    async def fake_execute(operation, *, provider, credential, base_url, mode, **params):
        seen.update(params=params)
        return {"items": [], "nextCursor": None}

    gateway = PMGateway()
    gateway.execute = fake_execute  # type: ignore[method-assign]
    server = mcp.build_server(gateway=gateway)
    await server.call_tool(
        "list_work_items",
        {
            "provider": "plane",
            "credential": "secret",
            "workspaceId": "ws-1",
            "containerId": "project-1",
            "limit": 25,
            "query": "login",
        },
    )
    assert seen["params"]["workspaceId"] == "ws-1"
    assert seen["params"]["containerId"] == "project-1"
    assert seen["params"]["limit"] == 25
    assert seen["params"]["query"] == "login"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments,message",
    [
        ({}, "Field required"),
        ({"provider": "plane"}, "Field required"),
        ({"credential": "secret"}, "Field required"),
    ],
)
async def test_tool_call_rejects_missing_provider_context(
    arguments: dict[str, str], message: str
) -> None:
    pytest.importorskip("mcp")
    from mcp.server.mcpserver.exceptions import ToolError

    server = mcp.build_server(gateway=PMGateway())
    with pytest.raises(ToolError, match=message):
        await server.call_tool("get_capabilities", arguments)


@pytest.mark.asyncio
async def test_tool_call_rejects_unknown_provider() -> None:
    pytest.importorskip("mcp")
    server = mcp.build_server(gateway=PMGateway())
    result = await server.call_tool(
        "get_capabilities", {"provider": "unknown", "credential": "secret"}
    )
    assert "Unknown provider" in result.content[0].text
    assert "PM Gateway error (400)" in result.content[0].text


@pytest.mark.asyncio
async def test_unsupported_operation_surfaces_sdk_error() -> None:
    pytest.importorskip("mcp")
    gateway = PMGateway()

    async def fail(*args, **kwargs):
        raise HTTPException(status_code=501, detail="Unsupported by provider")

    gateway.execute = fail  # type: ignore[method-assign]
    server = mcp.build_server(gateway=gateway)
    result = await server.call_tool(
        "update_work_item",
        {
            "provider": "plane",
            "credential": "secret",
            "workspaceId": "ws-1",
            "workItemId": "item-1",
            "work_item_patch": {"title": "New"},
        },
    )
    assert "PM Gateway error (501)" in result.content[0].text
