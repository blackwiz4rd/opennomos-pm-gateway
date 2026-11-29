"""MCP server exposing the PM Gateway operations as tools.

The MCP server is an *additional transport* for the vendor-neutral PM
interoperability API. It does not import OpenNomos backend code, share its
database, or persist credentials: the provider credential and provider
identity are supplied per tool call and forwarded to the in-process SDK.

Two transports are supported:

* ``stdio`` (default) for local/embedded use.
* ``streamable-http`` at ``/mcp`` for hosted deployments, stateless per the
  2026-07-28 MCP revision (no session id).

Install and run::

    python -m pip install 'opennomos-pm-gateway[mcp]'
    pm-gateway-mcp                       # stdio
    pm-gateway-mcp --transport streamable-http --port 8086
"""

from __future__ import annotations

import argparse
import inspect
import json
import logging
from typing import Any, get_args, get_origin

from fastapi import HTTPException

from pm_gateway.impl import provider_api
from pm_gateway.sdk import Operation, PMGateway, Provider, ProviderMode

__all__ = [
    "TOOL_NAMES",
    "OperationSpec",
    "build_server",
    "get_operation_specs",
    "main",
    "run_stdio",
]

logger = logging.getLogger("pm_gateway.mcp")

# Parameters owned by the SDK facade. They are injected from the dedicated
# ``provider``/``credential``/``base_url``/``mode`` tool arguments and must
# never be accepted directly from the caller (no credential smuggling).
_HEADER_PARAMS = frozenset(
    {
        "x_pm_provider",
        "x_pm_provider_credential",
        "x_pm_provider_base_url",
        "x_pm_provider_mode",
    }
)

# Tool argument names reserved by the MCP facade.
_RESERVED_ARGUMENTS = frozenset({"provider", "credential", "base_url", "mode"})


class OperationSpec:
    """Description of one PM operation, derived from the generated contract."""

    def __init__(
        self,
        operation: Operation,
        parameters: list[dict[str, Any]],
        required: list[str],
        description: str,
    ) -> None:
        self.operation = operation
        self.parameters = parameters
        self.required = required
        self.description = description

    @property
    def tool_name(self) -> str:
        return self.operation.value

    def input_schema(self) -> dict[str, Any]:
        """JSON Schema for the tool arguments (used by tests and discovery)."""
        properties: dict[str, Any] = {}
        for parameter in self.parameters:
            name = parameter["name"]
            properties[name] = {
                key: value for key, value in parameter.items() if key != "name"
            }
        properties["provider"] = {"type": "string", "description": "PM provider key."}
        properties["credential"] = {
            "type": "string",
            "description": "Provider credential for this request; never persisted or logged.",
        }
        properties["base_url"] = {"type": "string", "description": "Optional provider API base URL."}
        properties["mode"] = {"type": "string", "description": "Optional provider mode."}
        return {
            "type": "object",
            "properties": properties,
            "required": ["provider", "credential", *self.required],
            "additionalProperties": False,
        }


def _annotation_schema(annotation: Any) -> dict[str, Any]:
    """Map a Python annotation to a minimal JSON schema fragment."""
    origin = get_origin(annotation)
    if origin is not None:
        args = [arg for arg in get_args(annotation) if arg is not type(None)]
        if origin in (list, set, tuple):
            return {"type": "array", "items": _annotation_schema(args[0]) if args else {}}
        if len(args) == 1:
            return _annotation_schema(args[0])
        return {}
    if annotation is str:
        return {"type": "string"}
    if annotation is bool:
        return {"type": "boolean"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is float:
        return {"type": "number"}
    if hasattr(annotation, "model_json_schema"):
        try:
            return {"type": "object", **annotation.model_json_schema()}
        except Exception:
            return {"type": "object"}
    return {}


def _unwrap_annotation(annotation: Any) -> tuple[Any, list[Any]]:
    """Unwrap Optional/Annotated layers, returning the base type and metadata."""
    from typing import Annotated

    metadata: list[Any] = []
    while True:
        if get_origin(annotation) is Annotated:
            metadata.extend(get_args(annotation)[1:])
            annotation = get_args(annotation)[0]
            continue
        args = get_args(annotation)
        if len(args) == 2 and type(None) in args:
            annotation = next(arg for arg in args if arg is not type(None))
            continue
        return annotation, metadata


def _parameter_spec(name: str, parameter: inspect.Parameter) -> dict[str, Any]:
    """Build a JSON-schema property for one generated base-method parameter."""
    from pydantic.fields import FieldInfo

    annotation, metadata = _unwrap_annotation(parameter.annotation)
    schema: dict[str, Any] = {}
    for item in metadata:
        if isinstance(item, FieldInfo):
            if item.description:
                schema["description"] = item.description
            # Pydantic v2 stores numeric/length constraints as metadata
            # objects (e.g. annotated_types.Ge, MinLen).
            for constraint in getattr(item, "metadata", ()):  # type: ignore[attr-defined]
                limit = getattr(constraint, "ge", None)
                if limit is not None:
                    schema["minimum"] = limit
                limit = getattr(constraint, "le", None)
                if limit is not None:
                    schema["maximum"] = limit
                limit = getattr(constraint, "min_length", None) or getattr(
                    constraint, "minLength", None
                )
                if limit is not None:
                    schema["minLength"] = limit
    schema.update(_annotation_schema(annotation))
    return {"name": name, **schema}


def _operation_description(operation: Operation, method: Any) -> str:
    doc = inspect.getdoc(method) if method else None
    if doc:
        return doc.strip()
    return f"PM Gateway operation: {operation.value}."


def get_operation_specs() -> list[OperationSpec]:
    """Derive operation specs from the generated base APIs (single source of truth)."""
    specs: list[OperationSpec] = []
    for operation in Operation:
        base = provider_api._OPERATION_BASES.get(operation.value)
        method = getattr(base, operation.value, None) if base else None
        if method is None:
            specs.append(
                OperationSpec(operation, [], [], f"PM Gateway operation: {operation.value}.")
            )
            continue
        signature = inspect.signature(method)
        parameters: list[dict[str, Any]] = []
        required: list[str] = []
        for name, parameter in signature.parameters.items():
            if name in {"self", *_HEADER_PARAMS, "x_pm_workspace_slugs"}:
                continue
            spec = _parameter_spec(name, parameter)
            parameters.append(spec)
            # Generated base methods annotate optional values as
            # Annotated[T | None, ...] without a Python default, so presence of
            # None in the annotation is the authoritative optionality signal.
            annotation = parameter.annotation
            args = get_args(annotation)
            allows_none = type(None) in args or any(
                type(None) in get_args(arg) for arg in args
            )
            if parameter.default is inspect.Parameter.empty and not allows_none:
                required.append(name)
        specs.append(
            OperationSpec(
                operation=operation,
                parameters=parameters,
                required=required,
                description=_operation_description(operation, method),
            )
        )
    return specs


TOOL_NAMES = tuple(operation.value for operation in Operation)


def _plain(value: Any) -> Any:
    """Serialize generated Pydantic results to the HTTP wire shape."""
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", by_alias=True, exclude_none=True)
    return value


def _error_text(exc: HTTPException) -> str:
    detail = exc.detail
    if isinstance(detail, (dict, list)):
        detail = json.dumps(detail, default=str)
    return f"PM Gateway error ({exc.status_code}): {detail}"


async def _execute(spec: OperationSpec, arguments: dict[str, Any], gateway: PMGateway) -> Any:
    """Run one tool call through the in-process SDK."""
    provider_value = arguments.get("provider")
    credential = arguments.get("credential")
    if not provider_value or not credential:
        raise HTTPException(
            status_code=400,
            detail="Both 'provider' and 'credential' are required for every PM operation.",
        )
    try:
        provider = Provider(str(provider_value).lower())
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown provider: {provider_value}. "
                f"Expected one of: {', '.join(p.value for p in Provider)}."
            ),
        ) from exc

    params = {
        name: value
        for name, value in arguments.items()
        if name not in _RESERVED_ARGUMENTS and value is not None
    }
    mode_value = arguments.get("mode")
    mode = ProviderMode(str(mode_value).lower()) if mode_value else None
    return await gateway.execute(
        spec.operation,
        provider=provider,
        credential=credential,
        base_url=arguments.get("base_url"),
        mode=mode,
        **params,
    )


def _annotation_for_parameter(parameter: dict[str, Any]) -> Any:
    """Reverse a JSON-schema fragment into a Python annotation for discovery."""
    kind = parameter.get("type")
    if kind == "array":
        return list[_annotation_for_parameter(parameter.get("items", {}))]
    if kind == "integer":
        return int
    if kind == "boolean":
        return bool
    if kind == "number":
        return float
    if kind == "object":
        return dict[str, Any]
    return str


async def _run_operation(
    arguments: dict[str, Any], spec: OperationSpec, gateway: PMGateway
) -> str:
    """Execute one tool call and serialize its result for the MCP transport."""
    try:
        result = await _execute(spec, arguments, gateway)
    except HTTPException as exc:
        return _error_text(exc)
    return json.dumps(_plain(result), default=str)


def _build_handler(spec: OperationSpec, gateway: PMGateway) -> Any:
    """Build a typed async handler with an explicit signature for MCP discovery.

    The MCP SDK derives tool schemas with ``inspect.signature``, so the handler
    must advertise a real, typed signature. Rather than generating source code
    and calling ``exec``, we build a single ordinary coroutine and attach an
    ``inspect.Signature`` describing the arguments. ``inspect.signature`` honours
    ``__signature__``, and the SDK validates arguments against it and passes
    every parameter (including omitted optionals as ``None``) as keyword
    arguments, which the ``**arguments`` coroutine captures directly.
    """

    async def handler(**arguments: Any) -> str:
        return await _run_operation(arguments, spec, gateway)

    # Required first, then optional, so Python's signature rules are respected
    # (generated base APIs list some required params after optional-looking ones).
    required_params = [p for p in spec.parameters if p["name"] in spec.required]
    optional_params = [p for p in spec.parameters if p["name"] not in spec.required]
    parameters: list[inspect.Parameter] = [
        inspect.Parameter("provider", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=str),
        inspect.Parameter("credential", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=str),
    ]
    for parameter in required_params + optional_params:
        name = parameter["name"]
        annotation = _annotation_for_parameter(parameter)
        if name in spec.required:
            parameters.append(
                inspect.Parameter(name, inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=annotation)
            )
        else:
            parameters.append(
                inspect.Parameter(
                    name,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    default=None,
                    annotation=annotation | None,
                )
            )
    parameters.extend(
        [
            inspect.Parameter(
                "base_url", inspect.Parameter.POSITIONAL_OR_KEYWORD, default=None, annotation=str | None
            ),
            inspect.Parameter(
                "mode", inspect.Parameter.POSITIONAL_OR_KEYWORD, default=None, annotation=str | None
            ),
        ]
    )
    handler.__signature__ = inspect.Signature(parameters, return_annotation=str)  # type: ignore[attr-defined]
    handler.__name__ = f"pm_{spec.tool_name}"
    handler.__doc__ = spec.description
    return handler


def build_server(gateway: PMGateway | None = None) -> Any:
    """Create an MCP server with one tool per PM Gateway operation.

    The return type is ``mcp.server.mcpserver.MCPServer`` (MCP SDK 2.x); it is
    typed as ``Any`` to keep this module importable without the ``mcp`` extra.
    """
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError as exc:  # pragma: no cover - exercised only without extra
        raise RuntimeError(
            "The 'mcp' extra is required. Install with: pip install 'opennomos-pm-gateway[mcp]'"
        ) from exc

    server = MCPServer(
        name="pm-gateway",
        title="OpenNomos PM Gateway",
        description=(
            "Vendor-neutral project-management interoperability tools. "
            "Provider credentials are supplied per call and never persisted."
        ),
        version="0.1.0",
    )
    gateway = gateway or PMGateway()

    for spec in get_operation_specs():
        server.tool(
            name=spec.tool_name,
            title=f"PM: {spec.operation.value.replace('_', ' ').title()}",
            description=spec.description,
        )(_build_handler(spec, gateway))

    return server


def run_stdio(gateway: PMGateway | None = None, server: Any = None) -> None:
    """Serve the MCP tools over stdio."""
    import anyio
    from mcp.server.stdio import stdio_server

    server = server or build_server(gateway)

    async def _serve() -> None:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())

    anyio.run(_serve)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="pm-gateway-mcp",
        description="Expose PM Gateway operations as MCP tools.",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="MCP transport (default: stdio).",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8086)
    args = parser.parse_args(argv)

    if args.transport == "stdio":
        run_stdio()
        return

    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - depends on installed extras
        raise RuntimeError(
            "The 'server' extra is required for HTTP transport: "
            "pip install 'opennomos-pm-gateway[server]'"
        ) from exc

    server = build_server()
    app = server.streamable_http_app()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":  # pragma: no cover
    main()
