# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Computer Interaction v1 tools, including retained image materialization."""

from __future__ import annotations

import base64
import hashlib
from typing import Annotated, Literal
from urllib.parse import quote

import httpx2
from pydantic import Field
from pydantic_ai import ModelRetry

from .clients import ServiceError, required
from .interaction_models import Action


class ComputerInteraction:
    def __init__(self, clients):
        self.clients = clients

    async def _image(self, payload: dict) -> str:
        if payload.get("media_type") != "image/png":
            raise ServiceError("unsupported_screenshot_format")
        size = payload.get("decoded_bytes")
        if type(size) is not int or not 0 < size <= 96 * 1024 * 1024:
            raise ServiceError("invalid_screenshot_size")
        if payload.get("disposition") == "inline":
            try:
                raw = base64.b64decode(payload["base64"], validate=True)
            except (KeyError, TypeError, ValueError):
                raise ServiceError("invalid_screenshot") from None
        elif payload.get("disposition") == "artifact":
            artifact_id = payload.get("artifact_id")
            if not isinstance(artifact_id, str) or not artifact_id:
                raise ServiceError("invalid_screenshot_artifact")
            # Fetch only from the configured authenticated service, never a response URL.
            url = self.clients.settings.services.computer_use_url
            try:
                async with self.clients.http.stream(
                    "GET", url + "/artifacts/" + quote(artifact_id, safe="")
                ) as response:
                    if response.status_code != 200:
                        raise ServiceError(f"service_http_{response.status_code}")
                    chunks = bytearray()
                    async for chunk in response.aiter_bytes():
                        chunks.extend(chunk)
                        if len(chunks) > size:
                            raise ServiceError("invalid_screenshot_size")
                    raw = bytes(chunks)
            except httpx2.HTTPError:
                raise ServiceError("screenshot_artifact_failed") from None
        else:
            raise ServiceError("invalid_screenshot")
        if (len(raw) != size or hashlib.sha256(raw).hexdigest() != payload.get("sha256")
                or not raw.startswith(b"\x89PNG\r\n\x1a\n")):
            raise ServiceError("invalid_screenshot")
        return base64.b64encode(raw).decode("ascii")

    async def _materialize(self, value):
        if isinstance(value, list):
            return [await self._materialize(item) for item in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, item in value.items():
            if key == "image" and isinstance(item, dict):
                result[key] = {k: v for k, v in item.items() if k != "base64"}
                try:
                    result["screenshot"] = await self._image(item)
                except ServiceError as error:
                    # Preserve action execution/verification facts even if evidence expired.
                    result["observation_error"] = error.code
            else:
                result[key] = await self._materialize(item)
        return result

    async def _request(self, method, route, *, data=None, params=None, mutating=False):
        envelope = await self.clients.request(
            "computer", method, route, data=data, params=params, mutating=mutating,
            interaction_errors=True,
        )
        if envelope.get("ok") is not True or not isinstance(envelope.get("data"), dict):
            raise ServiceError("invalid_interaction_response", uncertain=mutating)
        return await self._materialize(envelope)

    async def computer(
        self,
        action: Literal["screenshot", "screen", "capabilities"] = "screenshot",
        root_id: str | None = None,
        display_id: str | None = None,
    ) -> dict:
        """Observe the desktop. Screenshot returns data.state.header.state_id and geometry.

        Use that state_id with computer_action; choose capture_px for screenshot pixels
        or desktop_px for absolute desktop coordinates. root_id and display_id are exclusive.
        A window/root capture is needed for focused keyboard input. Discover roots with
        accessibility. Refresh observations after actions or expired-state errors.
        """
        if root_id and display_id:
            raise ModelRetry("Supply root_id or display_id, not both")
        routes = {"screenshot": "/screenshot/", "screen": "/screenshot/screen",
                  "capabilities": "/screenshot/capabilities"}
        if action not in routes:
            raise ModelRetry("Unknown computer observation")
        params = {k: v for k, v in {"root_id": root_id, "display_id": display_id}.items()
                  if v is not None} if action == "screenshot" else None
        return await self._request("GET", routes[action], params=params)

    async def computer_action(
        self,
        state_id: str,
        actions: Annotated[list[Action], Field(min_length=1, max_length=20)],
        idempotency_key: str | None = None,
        deadline_ms: Annotated[int, Field(ge=100, le=120_000)] = 30_000,
    ) -> dict:
        """Execute explicit actions against an observed state, all in one lane.

        Each action is an object, e.g. {"action":"click","target":{"point":
        {"space":"capture_px","x":30,"y":14}}}. Visual targets are
        {"point":{space,x,y}}, {"region":{space,x,y,width,height}} or
        {"focused":true} (keyboard); semantic targets are {"ref":...} from a
        retained accessibility snapshot. Never mix lanes in a batch. Click count 1/2/3 selects single/double/triple click. hold_key is a
        bounded press/release; mouse_down/up must balance within the same batch.
        Inspect every result's execution, verification, cleanup and successor.
        HTTP success is not proof of action success. Use final_successor_state_id
        for the next action only with its returned evidence, or observe again.
        Never blindly repeat an uncertain action. An explicit idempotency_key must
        be reused only with the identical request, never for a different action.
        """
        required(state_id=state_id, actions=actions)
        data = {"state_id": state_id, "actions": [a.model_dump(by_alias=True) for a in actions],
                "deadline_ms": deadline_ms}
        if idempotency_key is not None:
            data["idempotency_key"] = idempotency_key
        return await self._request("POST", "/actions", data=data, mutating=True)

    async def list_roots(self, *, windows_only=False, limit=100, query=None, include_transient=False):
        """List desktop roots with the controller's independent discovery limit of 500."""
        route = "/accessibility/windows" if windows_only else "/accessibility/roots"
        params = {"limit": limit}
        if query is not None:
            params["query"] = query
        if include_transient:
            params["include_transient"] = True
        return await self._request("GET", route, params=params)

    async def accessibility(
        self,
        command: Literal["roots", "windows", "capabilities", "snapshot", "search",
                         "expand", "inspect", "read_text"],
        state_id: str | None = None,
        ref: str | None = None,
        root_id: str | None = None,
        scope: Literal["active_window", "root", "desktop"] = "active_window",
        view: Literal["actionable", "tree"] = "actionable",
        query: str | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 100,
        depth: Annotated[int, Field(ge=1, le=100)] = 1,
        fields: list[Literal["name", "description", "role", "value", "text", "states",
                             "actions", "bounds", "children", "selection", "focus"]] | None = None,
        cursor: str | None = None,
        refresh: bool = False,
        offset: Annotated[int, Field(ge=0)] = 0,
        length: Annotated[int, Field(ge=1, le=65_536)] = 4096,
        source: Literal["snapshot", "live"] = "snapshot",
    ) -> dict:
        """Discover windows/roots and inspect retained accessibility evidence.

        snapshot returns data.state.header.state_id and nodes with refs/actions.
        Use these refs with computer_action on that semantic state. search requires
        query; expand/inspect/read_text require ref; inspect also requires fields.
        Pagination uses cursor. Refreshed reads can return a new result_state_id.
        Protected or unsupported fields are not evidence that a value is absent.
        """
        if command in ("roots", "windows"):
            return await self.list_roots(windows_only=command == "windows", limit=limit, query=query)
        if command == "capabilities":
            return await self._request("GET", "/accessibility/capabilities")
        if command == "snapshot":
            if root_id is not None:
                scope = "root"
            scope_data = {"type": scope}
            if scope == "root":
                scope_data.update(required(root_id=root_id))
            data = {"scope": scope_data, "view": view, "retain": True, "max_nodes": limit}
            if query is not None:
                data["query"] = query
        else:
            data = required(state_id=state_id)
            if command == "search":
                data.update(required(query=query), limit=limit)
            elif command in ("expand", "inspect", "read_text"):
                data.update(required(ref=ref))
                if command == "expand":
                    data.update(depth=depth, max_nodes=limit, refresh=refresh)
                elif command == "inspect":
                    data.update(required(fields=fields), refresh=refresh)
                else:
                    data.update(offset=offset, length=length, source=source)
            else:
                raise ModelRetry("Unknown accessibility command")
            if cursor is not None and command in ("search", "expand"):
                data["cursor"] = cursor
        route = "read-text" if command == "read_text" else command
        return await self._request("POST", "/accessibility/" + route, data=data)
