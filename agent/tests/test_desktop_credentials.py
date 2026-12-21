# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import hashlib

import pytest

from noca_agent import desktop_credentials as credentials


def test_independent_credentials(tmp_path, capsys):
    registry = tmp_path / "tokens"
    registry.write_text("legacy\tcomputer.debug\n")
    registry.chmod(0o600)
    alice, bob, replacement = [tmp_path / name for name in ("alice", "bob", "replacement")]

    def command(*args):
        credentials.main(["--token-file", str(registry), *map(str, args)])
        return capsys.readouterr().out.strip()

    first = command("issue", "--out", alice)
    other = command("issue", "--out", bob)
    assert alice.stat().st_mode & 0o777 == 0o600
    assert registry.stat().st_mode & 0o777 == 0o600
    assert first == "sha256:" + hashlib.sha256(alice.read_bytes().strip()).hexdigest()
    assert first + "\tcomputer.observe.visual\n" in registry.read_text()
    assert alice.read_text().strip() not in registry.read_text()
    assert other != first

    with pytest.raises(SystemExit):
        command("rotate", first, "--out", bob)
    assert first in registry.read_text()
    second = command("rotate", first, "--out", replacement)
    assert second != first and second in registry.read_text()
    assert first not in registry.read_text()
    with pytest.raises(SystemExit):
        command("revoke", first)
    command("revoke", second)
    assert registry.read_text() == f"legacy\tcomputer.debug\n{other}\tcomputer.observe.visual\n"


def test_no_accidental_grants(tmp_path):
    token_file = tmp_path / "tokens"
    secret = tmp_path / "secret"
    token_file.write_text("original\n")
    token_file.chmod(0o644)
    with pytest.raises(SystemExit):
        credentials.main(["--token-file", str(token_file), "issue", "--out", str(secret)])
    assert not secret.exists()
    token_file.chmod(0o600)
    with pytest.raises(SystemExit):
        credentials.main(["--token-file", str(token_file), "issue", "--out", str(token_file)])
    assert token_file.read_text() == "original\n"


def test_rotate_preserves_explicit_grant(tmp_path, capsys):
    registry = tmp_path / "tokens"
    def command(*args):
        credentials.main(["--token-file", str(registry), *map(str, args)])
        return capsys.readouterr().out.strip()

    first = command("issue", "--allow-input", "--out", tmp_path / "first")
    second = command("rotate", first, "--out", tmp_path / "second")
    assert registry.read_text() == second + "\tcomputer.observe.visual,computer.act.visual\n"
