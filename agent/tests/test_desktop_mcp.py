# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import base64
import json

import httpx2
import pytest
from starlette.testclient import TestClient

from interaction_fixtures import PNG, image_payload, screenshot
from noca_agent import desktop_credentials as credentials
from noca_agent.desktop_mcp import create_app


def rpc(client, method="tools/list", **params):
    response = client.post("/mcp", json={
        "jsonrpc": "2.0", "method": method, "params": params, "id": 1,
    })
    response.raise_for_status()
    return response.json()["result"]


def tool(client, name, **arguments):
    return rpc(client, "tools/call", name=name, arguments=arguments)


@pytest.fixture
def controller():
    calls = []
    roots = [
        {"root_id": "one", "title": "Editor", "focused": True, "capabilities": ["visual_observe"]},
        {"root_id": "two", "title": "Calculator", "focused": False, "capabilities": ["visual_observe"]},
    ]

    def service(request):
        calls.append(request)
        assert request.url.host == "desktop"
        if request.url.path == "/accessibility/windows":
            return httpx2.Response(200, json={"ok": True, "data": {"roots": roots}})
        if request.url.path == "/screenshot/":
            root = request.url.params["root_id"]
            result = screenshot(image_payload("artifact" if root == "two" else "inline"))
            result["data"]["state"]["header"].update(
                root_id=root, expires_at="2099-01-01T00:00:00Z",
            )
            return httpx2.Response(200, json=result)
        if request.url.path == "/artifacts/artifact_test":
            return httpx2.Response(200, content=base64.b64decode(PNG))
        pytest.fail(f"Unexpected call to {request.url.path}")

    return roots, calls, service


@pytest.fixture
def registry(tmp_path):
    credentials.main(["--token-file", str(tmp_path / "tokens"), "issue",
                      "--out", str(tmp_path / "client")])
    return tmp_path / "tokens"


def connect(registry, service, **options):
    app = create_app(controller="https://desktop", ca_file=None, token_file=registry,
                     hosts=["desktop-mcp"], transport=httpx2.MockTransport(service), **options)
    token = registry.with_name("client").read_text().strip()
    return TestClient(app, base_url="https://desktop-mcp", headers={
        "accept": "application/json, text/event-stream", "authorization": f"Bearer {token}",
        "mcp-protocol-version": "2025-11-25",
    })


def test_observe_focus_and_selected_windows(controller, registry):
    roots, calls, service = controller
    with connect(registry, service) as client:
        tools = rpc(client)["tools"]
        assert {t["name"] for t in tools} == {"list_windows", "window_screenshot"}
        assert all(t["annotations"]["readOnlyHint"] for t in tools)
        for selected in ("one", "two"):
            result = tool(client, "list_windows")
            windows = result["structuredContent"]["windows"]
            assert json.loads(result["content"][0]["text"])["windows"] == windows
            assert [w["root_id"] for w in windows if w["focused"]] == [selected]
            capture = tool(client, "window_screenshot", root_id=selected)
            assert capture["structuredContent"]["root_id"] == selected
            assert capture["structuredContent"]["state_id"] == "state_test"
            assert capture["content"][1] == {"type": "image", "mimeType": "image/png", "data": PNG}
            for root in roots:
                root["focused"] = not root["focused"]
        assert all(r.headers["authorization"] == client.headers["authorization"] for r in calls)
        assert calls[-1].url.path == "/artifacts/artifact_test"


def test_denies_mutations_and_unknown_roots(controller, registry):
    _, calls, service = controller
    with connect(registry, service) as client:
        assert tool(client, "type_text", state_id="state_test", text="bad")["isError"]
        assert tool(client, "window_screenshot")["isError"]
        assert tool(client, "list_windows", url="https://elsewhere")["isError"]
        assert not calls
        assert tool(client, "window_screenshot", root_id="desktop")["isError"]
        assert [r.url.path for r in calls] == ["/accessibility/windows"]


def test_authentication_and_live_revocation(controller, registry):
    _, calls, service = controller
    with connect(registry, service) as client:
        assert client.post("/mcp", json={}, headers={"authorization": "Bearer wrong"}).status_code == 401
        assert client.post("/mcp", json={}, headers={"origin": "https://elsewhere"}).status_code == 403
        assert client.post("/mcp", json={}, headers={"host": "elsewhere"}).status_code == 421
        assert rpc(client)["tools"]
        registry.write_text(registry.read_text().replace(credentials.OBSERVE, credentials.INPUT))
        assert client.post("/mcp").status_code == 401
        registry.unlink()
        assert client.post("/mcp").status_code == 401
        assert not calls


def test_refuse_plain_http_controller(registry):
    with pytest.raises(ValueError):
        create_app(controller="http://desktop", ca_file=None, token_file=registry,
                   hosts=["desktop-mcp"])
