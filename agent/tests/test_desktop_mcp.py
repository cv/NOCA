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


def test_untitled_window_can_be_listed_and_captured(controller, registry):
    roots, _, service = controller
    del roots[0]["title"]
    with connect(registry, service) as client:
        windows = tool(client, "list_windows")["structuredContent"]["windows"]
        assert windows == [
            {"root_id": "one", "title": None, "focused": True},
            {"root_id": "two", "title": "Calculator", "focused": False},
        ]
        capture = tool(client, "window_screenshot", root_id="one")
        assert capture["structuredContent"]["root_id"] == "one"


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


@pytest.mark.parametrize("title", ["Editor", None])
def test_input_needs_explicit_approval_and_preserves_controller_checks(
    controller, registry, tmp_path, capsys, title,
):
    from concurrent.futures import ThreadPoolExecutor
    import time
    from noca_agent.desktop_mcp import main

    roots, calls, observe = controller
    if title is None:
        del roots[0]["title"]
    registry.unlink()
    registry.with_name("client").unlink()
    credentials.main(["--token-file", str(registry), "issue", "--allow-input",
                      "--out", str(registry.with_name("client"))])
    backend = tmp_path / "backend"
    credentials.main(["--token-file", str(tmp_path / "controller"), "issue",
                      "--allow-input", "--out", str(backend)])
    capsys.readouterr()
    approvals = tmp_path / "requests"
    approvals.mkdir(mode=0o700)
    mutations = []

    def service(request):
        assert request.headers["authorization"] == "Bearer " + backend.read_text().strip()
        if request.url.path != "/actions":
            return observe(request)
        mutations.append(json.loads(request.content))
        if len(mutations) == 1:
            return httpx2.Response(409, json={"ok": False, "error": {"code": "state_stale"}})
        return httpx2.Response(200, json={"ok": True, "data": {
            "results": [{"dispatched": True, "execution": {"status": "dispatched"},
                         "cleanup": {"status": "not_needed"}}],
        }})

    def type_text(client, text="42"):
        return tool(client, "type_text", state_id="state_test", text=text)

    def decide(command):
        deadline = time.monotonic() + 3
        while not list(approvals.glob("*.pending")) and time.monotonic() < deadline:
            time.sleep(0.01)
        main(["pending", str(approvals)])
        request = json.loads(capsys.readouterr().out)
        assert request["text"] == "42" and request["title"] == title
        assert request["root_id"] == "one" and request["state_id"] == "state_test"
        assert backend.read_text().strip() not in json.dumps(request)
        main([command, str(approvals), request["id"]])

    with connect(registry, service, approval_dir=approvals, controller_token=backend) as client:
        assert "type_text" in {t["name"] for t in rpc(client)["tools"]}
        assert type_text(client)["isError"]
        assert not calls
        with ThreadPoolExecutor(max_workers=1) as workers:
            for mode in ("deny", "focus_change", "stale", "dispatch", "revoke"):
                roots[0]["focused"] = True
                assert not tool(client, "window_screenshot", root_id="one").get("isError")
                assert type_text(client, "42\n")["isError"]
                future = workers.submit(type_text, client)
                if mode == "focus_change":
                    roots[0]["focused"] = False
                if mode == "revoke":
                    deadline = time.monotonic() + 3
                    while not list(approvals.glob("*.pending")) and time.monotonic() < deadline:
                        time.sleep(0.01)
                    registry.unlink()
                decide("deny" if mode == "deny" else "approve")
                result = future.result(timeout=3)
                if mode == "dispatch":
                    assert result["structuredContent"]["execution"] == "dispatched"
                    assert type_text(client)["isError"]
                else:
                    assert result["isError"]
                if mode == "deny":
                    message = result["content"][0]["text"].lower()
                    assert "no input sent" in message
                    assert "do not retry" in message
                assert not list(approvals.iterdir())
    assert len(mutations) == 2
    for mutation in mutations:
        assert mutation["state_id"] == "state_test"
        action, = mutation["actions"]
        assert action["target"] == {"focused": True} and action["text"] == "42"
        assert mutation["idempotency_key"]


def test_authorized_server_refuses_observer_and_mixed_registry(controller, registry, tmp_path):
    _, calls, service = controller
    backend = tmp_path / "backend"
    credentials.main(["--token-file", str(tmp_path / "controller"), "issue",
                      "--allow-input", "--out", str(backend)])
    options = {"approval_dir": tmp_path, "controller_token": backend}
    with connect(registry, service, **options) as client:
        assert client.post("/mcp").status_code == 401
        registry.write_text(registry.read_text().replace(credentials.OBSERVE, credentials.INPUT))
        credentials.main(["--token-file", str(registry), "issue", "--allow-input",
                          "--out", str(tmp_path / "another")])
        assert client.post("/mcp").status_code == 401
        assert not calls


def test_no_partial_or_shared_input_configuration(controller, registry, tmp_path):
    _, calls, service = controller
    with pytest.raises(ValueError):
        connect(registry, service, approval_dir=tmp_path)
    registry.write_text(registry.read_text().replace(credentials.OBSERVE, credentials.INPUT))
    with connect(registry, service, approval_dir=tmp_path, controller_token=tmp_path / "client") as client:
        assert tool(client, "list_windows")["isError"]
        assert not calls


def test_expired_state_never_reaches_approval(controller, registry, tmp_path):
    _, calls, service = controller
    registry.write_text(registry.read_text().replace(credentials.OBSERVE, credentials.INPUT))
    backend = tmp_path / "backend"
    credentials.main(["--token-file", str(tmp_path / "controller"), "issue",
                      "--allow-input", "--out", str(backend)])

    def expired(request):
        response = service(request)
        if request.url.path != "/screenshot/":
            return response
        body = response.json()
        body["data"]["state"]["header"]["expires_at"] = "2020-01-01T00:00:00Z"
        return httpx2.Response(200, json=body)

    with connect(registry, expired, approval_dir=tmp_path, controller_token=backend) as client:
        assert tool(client, "window_screenshot", root_id="one")["structuredContent"]
        assert tool(client, "type_text", state_id="state_test", text="42")["isError"]
        assert all(r.method == "GET" for r in calls)
        assert not list(tmp_path.glob("*.pending"))
