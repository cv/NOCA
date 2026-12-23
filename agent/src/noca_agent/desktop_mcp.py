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
from .desktop_approval import Approval, decide, expired
from .desktop_credentials import INPUT, OBSERVE, fingerprint, grant, read_tokens, require_private
from .interaction_models import TypeText


def _tool(name, description, **properties):
    return types.Tool(
        name=name, description=description,
        input_schema={"type": "object", "properties": properties,
                      "required": list(properties), "additionalProperties": False},
        annotations=types.ToolAnnotations(read_only_hint=name != "type_text"),
    )


def _result(metadata, image=None):
    blocks = [types.TextContent(text=json.dumps(metadata))]
    if image:
        blocks.append(types.ImageContent(data=image, mime_type="image/png"))
    return types.CallToolResult(content=blocks, structured_content=metadata)


def _error(message):
    return types.CallToolResult(content=[types.TextContent(text=message)], is_error=True)


def _admit(token_file, identifier, allow_input):
    lines = read_tokens(token_file)
    _, scopes = grant(lines, identifier)
    if allow_input:
        if scopes != INPUT or len(lines) != 1:
            raise ValueError("Use a dedicated single-client input registry")
    elif scopes != OBSERVE:
        raise ValueError("Observer scope required")


class _Bearer:
    """Authenticate every HTTP request, including discovery and notifications."""

    def __init__(self, app, token_file, allow_input):
        self.allow_input = allow_input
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
                _admit(self.token_file, fingerprint(token), self.allow_input)
            except (OSError, ValueError):
                response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
                return await response(scope, receive, send)
        await self.app(scope, receive, send)


def _window(root):
    return {
        "root_id": root["root_id"], "title": root.get("title"), "focused": root["focused"],
        **{key: root[key] for key in ("app_name", "transient", "parent_root_id") if key in root},
    }


async def _windows(interaction):
    listing = await interaction.list_roots(windows_only=True, limit=500, include_transient=True)
    data = listing["data"]
    windows = [_window(root) for root in data["roots"] if "visual_observe" in root["capabilities"]]
    return {"windows": windows, "truncated": data["truncated"]}


async def _observe(interaction, name, arguments, approval, identifier):
    listing = await _windows(interaction)
    if name == "list_windows":
        return _result(listing)

    selected = arguments["root_id"]
    window = next((w for w in listing["windows"] if w["root_id"] == selected), None)
    if not window:
        return _error("Select a visual window returned by list_windows.")
    capture = await interaction.computer(root_id=selected)
    state = capture["data"]["state"]
    header = state["header"]
    if header["root_id"] != selected or not state.get("screenshot"):
        return _error("Window capture unavailable. List windows and observe again.")
    if approval:
        approval.remember(header, window, identifier)
    return _result({
        **{key: header[key] for key in ("root_id", "state_id", "expires_at")},
        "geometry": state["geometry"],
    }, state["screenshot"])


async def _type_text(interaction, arguments, controller, token_file, identifier, approval, cancelled):
    request = await approval.request(controller, identifier, cancelled, **arguments)
    if not request:
        return _error("No input sent. Approval cancelled, denied, unavailable or expired. "
                      "Stop now and report this result to the user. Do not retry.")
    listing = await _windows(interaction)
    if _window(request) not in listing["windows"]:
        return _error("The target changed. No input was sent.")
    # A revocation or rotation while awaiting the operator invalidates approval.
    _admit(token_file, identifier, True)
    if await cancelled() or expired(request):
        return _error("Approval cancelled or expired. No input sent. Do not retry.")
    action = TypeText(action="type_text", target={"focused": True}, text=request["text"])
    result = await interaction.computer_action(
        request["state_id"], [action], idempotency_key=request["id"],
    )
    outcome, = result["data"]["results"]
    if (outcome["execution"]["status"] != "dispatched" or not outcome["dispatched"]
            or outcome["cleanup"]["status"] not in ("not_needed", "completed")):
        return _error("Dispatch or cleanup incomplete. Inspect the desktop. Do not retry.")
    return _result({"execution": "dispatched", "state_id": request["state_id"]})


def create_app(*, controller, ca_file, token_file, hosts, transport=None,
               approval_dir=None, controller_token=None):
    controller = http_url(controller)
    if not controller or not controller.startswith("https://"):
        raise ValueError("The computer controller requires HTTPS")
    trust = tls_context(ca_file)
    tools = [
        _tool("list_windows", "List up to 500 visual windows and popups with focus. Check truncated for omissions."),
        _tool("window_screenshot", "Capture a selected window using its exact list_windows root_id.",
              root_id={"type": "string", "minLength": 1, "maxLength": 256}),
    ]
    if (approval_dir is None) != (controller_token is None):
        raise ValueError("Input mode needs both a private approval directory and controller token")
    approval = Approval(approval_dir) if approval_dir is not None else None
    if approval:
        require_private(controller_token)
        tools.append(_tool(
            "type_text", "Request owner approval to type into the last captured focused window.",
            state_id={"type": "string", "minLength": 1, "maxLength": 256},
            text={"type": "string", "minLength": 1, "maxLength": 80, "not": {"pattern": "[^ -~]"}},
        ))
    schemas = {tool.name: Draft202012Validator(tool.input_schema) for tool in tools}

    # Each HTTP POST has its own MCP dispatcher. Correlate only the active
    # input call, including the time spent rechecking focus after approval.
    active_input: dict[tuple[str, int | str], bool] = {}

    async def cancel(context, params):
        client = fingerprint(context.request.headers["authorization"].removeprefix("Bearer "))
        key = (client, params.request_id)
        if key in active_input:
            active_input[key] = True

    async def type_text(context, interaction, identifier, arguments):
        if active_input:
            return _error("An input request is already active. Do not retry.")
        key = (identifier, context.request_id)
        active_input[key] = False

        async def cancelled():
            return await context.request.is_disconnected() or active_input[key]

        try:
            return await _type_text(interaction, arguments, controller, token_file,
                                    identifier, approval, cancelled)
        finally:
            del active_input[key]

    async def discover(context, params):
        return types.ListToolsResult(tools=tools)

    async def call(context, params):
        arguments = params.arguments or {}
        schema = schemas.get(params.name)
        if not schema or not schema.is_valid(arguments):
            return _error("Unsupported desktop tool or invalid arguments.")
        token = context.request.headers["authorization"].removeprefix("Bearer ")
        identifier = fingerprint(token)
        if approval:
            try:
                require_private(controller_token)
                token = controller_token.read_text(encoding="ascii").strip()
                if not token or fingerprint(token) == identifier:
                    raise ValueError
            except (ValueError, OSError):
                return _error("A separate controller credential is required.")
        settings = Settings(services=ServiceSettings(
            computer_use_url=controller, auth_token=token, ca_file=ca_file,
        ))
        try:
            connection = transport or httpx2.AsyncHTTPTransport(verify=trust, trust_env=False)
            async with ServiceClients(settings, transport=connection) as clients:
                if approval and params.name == "type_text":
                    return await type_text(context, clients.interaction, identifier, arguments)
                return await _observe(clients.interaction, params.name, arguments, approval, identifier)
        except ModelRetry as error:
            # The interaction client supplies guidance for recognized controller rejections.
            return _error(error.message)
        except ServiceError as error:
            if error.uncertain:
                return _error("Input outcome unknown. Inspect the desktop. Do not retry.")
            return _error("Desktop service unavailable or request refused. Stop and report "
                          "the failure to the user. Do not retry.")
        except (KeyError, TypeError, ValueError, OSError):
            return _error("Desktop request failed. Inspect the desktop and report the failure. "
                          "Do not retry.")

    server = Server("NOCA desktop", on_list_tools=discover, on_call_tool=call)
    if approval:
        server.add_notification_handler(
            "notifications/cancelled", types.CancelledNotificationParams, cancel,
        )
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, max_request_body_size=64 * 1024,
        transport_security=TransportSecuritySettings(allowed_hosts=hosts),
    )
    app.add_middleware(_Bearer, token_file=token_file, allow_input=bool(approval))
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
    serve.add_argument("--approval-dir", type=Path)
    serve.add_argument("--controller-token", type=Path)
    for name in ("pending", "approve", "deny"):
        command = commands.add_parser(name)
        command.add_argument("directory", type=Path)
        if name != "pending":
            command.add_argument("identifier")
    args = parser.parse_args(argv)
    if args.command != "serve":
        try:
            decide(args.directory, args.command, getattr(args, "identifier", None))
        except (OSError, ValueError):
            parser.error("No matching pending request in private directory")
        return
    hosts = [f"localhost:{args.port}", f"127.0.0.1:{args.port}", *args.allowed_host]
    app = create_app(controller=args.controller, ca_file=args.ca_file,
                     token_file=args.token_file, hosts=hosts,
                     approval_dir=args.approval_dir, controller_token=args.controller_token)
    uvicorn.run(app, host="127.0.0.1", port=args.port, ssl_certfile=args.cert,
                ssl_keyfile=args.key, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
