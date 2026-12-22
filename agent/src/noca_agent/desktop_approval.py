# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local, one-use operator approval for a focused-window typing request."""

import asyncio
from datetime import datetime
import json
from pathlib import Path
import re
import secrets
import tempfile
import time

from .desktop_credentials import require_private


def decide(directory: Path, command: str, identifier: str | None):
    require_private(directory, directory=True)
    if command == "pending":
        for request in directory.glob("*.pending"):
            require_private(request)
            print(json.dumps(json.loads(request.read_text(encoding="ascii"))))
        return
    if not identifier or not re.fullmatch("[0-9a-f]{32}", identifier):
        raise ValueError("Invalid request ID")
    suffix = {"approve": ".approved", "deny": ".denied"}[command]
    request = directory / (identifier + ".pending")
    require_private(request)
    request.rename(request.with_suffix(suffix))


class Approval:
    """Keep just the latest focused capture and at most one pending decision."""

    def __init__(self, directory: Path):
        require_private(directory, directory=True)
        self.directory = directory
        self.capture = None
        self.busy = False

    def remember(self, header, window, client):
        self.capture = None
        if window["focused"] is True:
            self.capture = {
                **window, "state_id": header["state_id"],
                "expires_at": header["expires_at"], "client": client,
            }

    async def request(self, controller, client, state_id, text):
        capture = self.capture
        if (self.busy or not capture or capture["client"] != client
                or capture["state_id"] != state_id):
            return None
        self.capture = None
        expiry = datetime.fromisoformat(capture["expires_at"]).timestamp()
        deadline = min(time.time() + 20, expiry)
        if deadline <= time.time():
            return None
        require_private(self.directory, directory=True)
        identifier = secrets.token_hex(16)
        request = {
            **capture, "controller": controller, "id": identifier,
            "tool": "type_text", "text": text,
        }
        encoded = json.dumps(request)
        pending = self.directory / (identifier + ".pending")
        approved = pending.with_suffix(".approved")
        denied = pending.with_suffix(".denied")
        self.busy = True
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.directory, encoding="ascii",
                                             delete_on_close=False) as staging:
                staging.write(encoded)
                staging.close()
                Path(staging.name).rename(pending)
            while time.time() < deadline:
                if denied.exists():
                    return None
                if approved.exists():
                    if approved.read_text(encoding="ascii") == encoded:
                        return request
                    return None
                await asyncio.sleep(0.1)
            return None
        finally:
            self.busy = False
            for path in (pending, approved, denied):
                path.unlink(missing_ok=True)
