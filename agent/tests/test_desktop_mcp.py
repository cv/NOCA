# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from threading import Event
import time
from types import SimpleNamespace

import httpx2
import pytest
from starlette.testclient import TestClient

from interaction_fixtures import PNG, image_payload, screenshot
from noca_agent import desktop_credentials as credentials
from noca_agent.desktop_mcp import create_app, main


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
        if request.url.path == "/actions":
            return httpx2.Response(200, json={"ok": True, "data": {"results": [{
                "dispatched": True, "execution": {"status": "dispatched"},
                "cleanup": {"status": "not_needed"},
            }]}})
        if request.url.path == "/accessibility/windows":
            return httpx2.Response(200, json={"ok": True, "data": {"roots": roots, "truncated": False}})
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


def connect(registry, service, *, wrap=None, **options):
    app = create_app(controller="https://desktop", ca_file=None, token_file=registry,
                     hosts=["desktop-mcp"], transport=httpx2.MockTransport(service), **options)
    token = registry.with_name("client").read_text().strip()
    return TestClient(wrap(app) if wrap else app, base_url="https://desktop-mcp", headers={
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
            assert result["structuredContent"]["truncated"] is False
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


def test_transient_window_beyond_first_200_can_be_selected(controller, registry):
    roots, _, service = controller
    popup = dict(roots[1], root_id="popup", app_name="Editor", transient=True,
                 parent_root_id="one", pid=123)
    windows = [dict(roots[1], root_id=str(i)) for i in range(499)]

    def desktop(request):
        if request.url.path != "/accessibility/windows":
            return service(request)
        params = request.url.params
        limit = int(params["limit"])
        assert limit <= 500
        visible = list(windows)
        if params.get("include_transient") == "true":
            visible.append(popup)
        visible.append(roots[0])
        return httpx2.Response(200, json={"ok": True, "data": {
            "roots": visible[:limit], "truncated": len(visible) > limit,
        }})

    with connect(registry, desktop) as client:
        listing = tool(client, "list_windows")["structuredContent"]
        assert len(listing["windows"]) == 500
        assert listing["truncated"] is True
        assert listing["windows"][-1] == {
            "root_id": "popup", "title": "Calculator", "focused": False,
            "app_name": "Editor", "transient": True, "parent_root_id": "one",
        }
        assert tool(client, "window_screenshot", root_id="popup")["structuredContent"]["root_id"] == "popup"


def test_denies_mutations_and_unknown_roots(controller, registry):
    _, calls, service = controller
    with connect(registry, service) as client:
        assert tool(client, "type_text", state_id="state_test", text="bad")["isError"]
        assert tool(client, "window_screenshot")["isError"]
        assert tool(client, "list_windows", url="https://elsewhere")["isError"]
        assert not calls
        assert tool(client, "window_screenshot", root_id="desktop")["isError"]
        assert [r.url.path for r in calls] == ["/accessibility/windows"]


@pytest.mark.parametrize(("code", "hint"), [
    ("root_gone", "fresh observation"),
    ("invalid_target", "correct the action arguments"),
    ("permission_denied", "do not retry"),
])
def test_controller_rejection_gives_safe_guidance(registry, code, hint):
    def reject(request):
        return httpx2.Response(400, json={
            "ok": False, "error": {"code": code, "message": "private controller detail"},
        })

    with connect(registry, reject) as client:
        result = tool(client, "list_windows")
        assert result["isError"]
        assert hint in result["content"][0]["text"].lower()
        assert "private controller detail" not in json.dumps(result)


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


def wait_pending(directory):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        pending = next(directory.glob("*.pending"), None)
        if pending:
            return pending.stem
        time.sleep(0.01)
    pytest.fail("No pending approval")


@pytest.fixture
def input_options(registry, tmp_path):
    registry.unlink()
    registry.with_name("client").unlink()
    credentials.main(["--token-file", str(registry), "issue", "--allow-input",
                      "--out", str(registry.with_name("client"))])
    backend = tmp_path / "backend"
    credentials.main(["--token-file", str(tmp_path / "controller"), "issue",
                      "--allow-input", "--out", str(backend)])
    approvals = tmp_path / "requests"
    approvals.mkdir(mode=0o700)
    return {"approval_dir": approvals, "controller_token": backend}


@pytest.mark.parametrize("title", ["Editor", None])
def test_input_needs_explicit_approval_and_preserves_controller_checks(
    controller, registry, input_options, capsys, title,
):
    roots, calls, observe = controller
    if title is None:
        del roots[0]["title"]
    backend = input_options["controller_token"]
    approvals = input_options["approval_dir"]
    capsys.readouterr()
    mutations = []

    def service(request):
        assert request.headers["authorization"] == "Bearer " + backend.read_text().strip()
        if request.url.path != "/actions":
            return observe(request)
        mutations.append(json.loads(request.content))
        if len(mutations) == 2:
            raise httpx2.ReadTimeout("private controller detail")
        if len(mutations) == 1:
            return httpx2.Response(409, json={"ok": False, "error": {"code": "state_stale"}})
        return observe(request)

    def type_text(client, text="42"):
        return tool(client, "type_text", state_id="state_test", text=text)

    def decide(command):
        wait_pending(approvals)
        main(["pending", str(approvals)])
        request = json.loads(capsys.readouterr().out)
        assert request["text"] == "42" and request["title"] == title
        assert request["root_id"] == "one" and request["state_id"] == "state_test"
        assert backend.read_text().strip() not in json.dumps(request)
        main([command, str(approvals), request["id"]])

    with connect(registry, service, **input_options) as client:
        assert "type_text" in {t["name"] for t in rpc(client)["tools"]}
        assert type_text(client)["isError"]
        assert not calls
        with ThreadPoolExecutor(max_workers=1) as workers:
            for mode in ("deny", "focus_change", "stale", "timeout", "dispatch", "revoke"):
                roots[0]["focused"] = True
                assert not tool(client, "window_screenshot", root_id="one").get("isError")
                assert type_text(client, "42\n")["isError"]
                future = workers.submit(type_text, client)
                if mode == "focus_change":
                    roots[0]["focused"] = False
                if mode == "revoke":
                    wait_pending(approvals)
                    registry.unlink()
                decide("deny" if mode == "deny" else "approve")
                result = future.result(timeout=3)
                if mode == "dispatch":
                    assert result["structuredContent"]["execution"] == "dispatched"
                    assert type_text(client)["isError"]
                else:
                    assert result["isError"]
                if mode == "stale":
                    assert "fresh observation" in result["content"][0]["text"].lower()
                if mode == "timeout":
                    message = result["content"][0]["text"].lower()
                    assert "unknown" in message and "do not retry" in message
                    assert "private controller detail" not in message
                if mode == "deny":
                    message = result["content"][0]["text"].lower()
                    assert "no input sent" in message
                    assert "do not retry" in message
                assert not list(approvals.iterdir())
    assert len(mutations) == 3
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


def test_cancelling_pending_request_removes_decision_and_consumes_capture(
    controller, registry, input_options,
):
    _, calls, service = controller
    approvals = input_options["approval_dir"]
    with connect(registry, service, **input_options) as client, ThreadPoolExecutor(1) as workers:
        tool(client, "window_screenshot", root_id="one")
        future = workers.submit(tool, client, "type_text", state_id="state_test", text="42")
        identifier = wait_pending(approvals)
        try:
            response = client.post("/mcp", json={
                "jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1},
            })
            assert response.status_code == 202
            assert future.result(timeout=3)["isError"]
        finally:
            if (approvals / f"{identifier}.pending").exists():
                main(["deny", str(approvals), identifier])
        assert not list(approvals.iterdir())
        assert tool(client, "type_text", state_id="state_test", text="42")["isError"]
        assert all(r.method == "GET" for r in calls)


@pytest.mark.parametrize("cancel", ["matching", "unrelated", "disconnect"])
def test_cancel_after_approval_before_dispatch(controller, registry, input_options, cancel):
    _, calls, observe = controller
    approvals = input_options["approval_dir"]
    checking = Event()
    resume = Event()
    disconnected = Event()

    async def service(request):
        if request.url.path == "/accessibility/windows" and calls:
            checking.set()
            assert await asyncio.to_thread(resume.wait, 3)
        return observe(request)

    def simulate_disconnect(app):
        async def wrapped(scope, receive, send):
            async def read():
                if disconnected.is_set():
                    return {"type": "http.disconnect"}
                return await receive()
            await app(scope, read, send)
        return wrapped

    client = connect(registry, service, wrap=simulate_disconnect, **input_options)
    with client, ThreadPoolExecutor(1) as workers:
        tool(client, "window_screenshot", root_id="one")
        future = workers.submit(tool, client, "type_text", state_id="state_test", text="42")
        main(["approve", str(approvals), wait_pending(approvals)])
        assert checking.wait(3)
        try:
            if cancel == "disconnect":
                disconnected.set()
            else:
                response = client.post("/mcp", json={
                    "jsonrpc": "2.0", "method": "notifications/cancelled",
                    "params": {"requestId": 1 if cancel == "matching" else 2},
                })
                assert response.status_code == 202
        finally:
            resume.set()
        result = future.result(timeout=3)
        assert not list(approvals.iterdir())
        writes = [r for r in calls if r.method == "POST"]
        if cancel == "unrelated":
            assert len(writes) == 1
        else:
            assert not writes
            assert result["isError"]


@pytest.mark.parametrize("expire_at_recheck", [False, True])
def test_approval_uses_remaining_capture_lifetime(
    controller, registry, input_options, monkeypatch, expire_at_recheck,
):
    from noca_agent import desktop_approval

    _, calls, observe = controller
    approvals = input_options["approval_dir"]
    now = time.time()
    expiry = now + 30
    monkeypatch.setattr(desktop_approval, "time", SimpleNamespace(time=lambda: now))

    def service(request):
        nonlocal now
        response = observe(request)
        if request.url.path == "/screenshot/":
            body = response.json()
            body["data"]["state"]["header"]["expires_at"] = datetime.fromtimestamp(
                expiry, timezone.utc,
            ).isoformat()
            return httpx2.Response(200, json=body)
        if expire_at_recheck and now > expiry - 20:
            now = expiry + 1
        return response

    with connect(registry, service, **input_options) as client, ThreadPoolExecutor(1) as workers:
        tool(client, "window_screenshot", root_id="one")
        future = workers.submit(tool, client, "type_text", state_id="state_test", text="42")
        identifier = wait_pending(approvals)
        now += 15 if expire_at_recheck else 25
        main(["approve", str(approvals), identifier])
        result = future.result(timeout=3)
        assert not list(approvals.iterdir())
        assert any(r.method == "POST" for r in calls) == (not expire_at_recheck)
        if expire_at_recheck:
            assert result["isError"]
        else:
            assert result["structuredContent"]["execution"] == "dispatched"


def test_expired_state_never_reaches_approval(controller, registry, input_options):
    _, calls, service = controller

    def expired(request):
        response = service(request)
        if request.url.path != "/screenshot/":
            return response
        body = response.json()
        body["data"]["state"]["header"]["expires_at"] = "2020-01-01T00:00:00Z"
        return httpx2.Response(200, json=body)

    with connect(registry, expired, **input_options) as client:
        assert tool(client, "window_screenshot", root_id="one")["structuredContent"]
        assert tool(client, "type_text", state_id="state_test", text="42")["isError"]
        assert all(r.method == "GET" for r in calls)
        assert not list(input_options["approval_dir"].iterdir())
