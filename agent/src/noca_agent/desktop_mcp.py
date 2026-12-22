# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve a single standalone computer controller over Streamable HTTP."""

import argparse
import json
from pathlib import Path

import httpx2
from jsonschema import Draft202012Validator
from mcp import types
from mcp.server import Server
from mcp.server.transport_security import TransportSecuritySettings
from pydantic_ai import ModelRetry
from starlette.datastructures import Headers
from starlette.responses import Response
import uvicorn

from .clients import ServiceClients, ServiceError, tls_context
from .config import ServiceSettings, Settings, http_url
from .desktop_credentials import OBSERVE, fingerprint, grant, read_tokens


def _tool(name, description, **properties):
    return types.Tool(
        name=name, description=description,
        input_schema={"type": "object", "properties": properties,
                      "required": list(properties), "additionalProperties": False},
        annotations=types.ToolAnnotations(read_only_hint=True),
    )


def _result(metadata, image=None):
    blocks = [types.TextContent(text=json.dumps(metadata))]
    if image:
        blocks.append(types.ImageContent(data=image, mime_type="image/png"))
    return types.CallToolResult(content=blocks, structured_content=metadata)


def _error(message):
    return types.CallToolResult(content=[types.TextContent(text=message)], is_error=True)


class _Bearer:
    """Authenticate every HTTP request, including discovery and notifications."""

    def __init__(self, app, token_file):
        self.app = app
        self.token_file = token_file

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = Headers(scope=scope).getlist("authorization")
            try:
                header, = headers
                scheme, _, token = header.partition(" ")
                if scheme != "Bearer" or not token:
                    raise ValueError
                _, scopes = grant(read_tokens(self.token_file), fingerprint(token))
                if scopes != OBSERVE:
                    raise ValueError
            except (OSError, ValueError):
                response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
                return await response(scope, receive, send)
        await self.app(scope, receive, send)


async def _observe(interaction, name, arguments):
    listing = await interaction.accessibility("windows", limit=200)
    windows = [
        {key: root[key] for key in ("root_id", "title", "focused")}
        for root in listing["data"]["roots"] if "visual_observe" in root["capabilities"]
    ]
    if name == "list_windows":
        return _result({"windows": windows})

    selected = arguments["root_id"]
    if not any(window["root_id"] == selected for window in windows):
        return _error("Select a visual window returned by list_windows.")
    capture = await interaction.computer(root_id=selected)
    state = capture["data"]["state"]
    header = state["header"]
    if header["root_id"] != selected or not state.get("screenshot"):
        return _error("Window capture unavailable. List windows and observe again.")
    return _result({
        **{key: header[key] for key in ("root_id", "state_id", "expires_at")},
        "geometry": state["geometry"],
    }, state["screenshot"])


def create_app(*, controller, ca_file, token_file, hosts, transport=None):
    controller = http_url(controller)
    if not controller or not controller.startswith("https://"):
        raise ValueError("The computer controller requires HTTPS")
    trust = tls_context(ca_file)
    tools = [
        _tool("list_windows", "List visual windows and identify the focused one."),
        _tool("window_screenshot", "Capture a selected window using its exact list_windows root_id.",
              root_id={"type": "string", "minLength": 1, "maxLength": 256}),
    ]
    schemas = {tool.name: Draft202012Validator(tool.input_schema) for tool in tools}

    async def discover(context, params):
        return types.ListToolsResult(tools=tools)

    async def call(context, params):
        arguments = params.arguments or {}
        schema = schemas.get(params.name)
        if not schema or not schema.is_valid(arguments):
            return _error("Unsupported desktop tool or invalid arguments.")
        token = context.request.headers["authorization"].removeprefix("Bearer ")
        settings = Settings(services=ServiceSettings(
            computer_use_url=controller, auth_token=token, ca_file=ca_file,
        ))
        try:
            connection = transport or httpx2.AsyncHTTPTransport(verify=trust, trust_env=False)
            async with ServiceClients(settings, transport=connection) as clients:
                return await _observe(clients.interaction, params.name, arguments)
        except (ServiceError, ModelRetry, KeyError, TypeError):
            return _error("Cannot observe window. Check credentials and take a fresh observation.")

    server = Server("NOCA desktop", on_list_tools=discover, on_call_tool=call)
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, max_request_body_size=64 * 1024,
        transport_security=TransportSecuritySettings(allowed_hosts=hosts),
    )
    app.add_middleware(_Bearer, token_file=token_file)
    return app


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--controller", required=True)
    serve.add_argument("--ca-file", type=Path)
    serve.add_argument("--token-file", required=True, type=Path)
    serve.add_argument("--cert", required=True)
    serve.add_argument("--key", required=True)
    serve.add_argument("--port", type=int, default=8443)
    serve.add_argument("--allowed-host", action="append", default=[])
    args = parser.parse_args(argv)
    hosts = [f"localhost:{args.port}", f"127.0.0.1:{args.port}", *args.allowed_host]
    app = create_app(controller=args.controller, ca_file=args.ca_file,
                     token_file=args.token_file, hosts=hosts)
    uvicorn.run(app, host="127.0.0.1", port=args.port, ssl_certfile=args.cert,
                ssl_keyfile=args.key, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
