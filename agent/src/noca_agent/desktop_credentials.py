# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Issue, rotate and revoke independent standalone computer controller credentials."""

import argparse
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile

OBSERVE = "computer.observe.visual"
INPUT = OBSERVE + ",computer.act.visual"


def fingerprint(token: str) -> str:
    return "sha256:" + hashlib.sha256(token.encode()).hexdigest()


def require_private(path: Path, *, directory=False):
    info = path.lstat()
    check = stat.S_ISDIR if directory else stat.S_ISREG
    if not check(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Expected an owner-only directory or file")


def read_tokens(path: Path) -> list[str]:
    require_private(path)
    return path.read_text(encoding="utf-8").splitlines()


def grant(lines: list[str], identifier: str) -> tuple[int, str]:
    """Only manage unambiguous, explicitly scoped SHA-256 records."""
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", identifier):
        raise ValueError("Invalid fingerprint")
    matches = [(i, scopes) for i, line in enumerate(lines)
               for token, _, scopes in [line.strip().partition("\t")]
               if token.strip() == identifier]
    if len(matches) != 1 or matches[0][1] not in (OBSERVE, INPUT):
        raise ValueError("Expected one managed credential")
    return matches[0]


def _update(args):
    registry = args.token_file
    try:
        lines = read_tokens(registry)
    except FileNotFoundError:
        lines = []

    scopes = INPUT if getattr(args, "allow_input", False) else OBSERVE
    if args.command != "issue":
        index, scopes = grant(lines, args.fingerprint)
        del lines[index]

    delivered = False
    temporary = None
    identifier = None
    try:
        if args.command != "revoke":
            token = secrets.token_urlsafe(32)
            identifier = fingerprint(token)
            lines.append(f"{identifier}\t{scopes}")
            require_private(args.out.parent, directory=True)
            if args.out.resolve() == registry.resolve():
                raise ValueError("Choose a separate output file")
            fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            delivered = True
            with os.fdopen(fd, "w", encoding="ascii") as output:
                output.write(token + "\n")
                output.flush()
                os.fsync(fd)

        with tempfile.NamedTemporaryFile(
            mode="w", dir=registry.parent, delete=False, encoding="utf-8"
        ) as staging:
            temporary = Path(staging.name)
            staging.writelines(line + "\n" for line in lines)
            staging.flush()
            os.fsync(staging.fileno())
        temporary.replace(registry)
    except Exception:
        if delivered:
            args.out.unlink(missing_ok=True)
        if temporary:
            temporary.unlink(missing_ok=True)
        raise
    return identifier


def main(argv=None):
    import fcntl

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token-file", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("issue", "rotate", "revoke"):
        command = commands.add_parser(name)
        if name == "issue":
            command.add_argument("--allow-input", action="store_true",
                                 help="Also grant computer.act.visual to this client")
        else:
            command.add_argument("fingerprint")
        if name != "revoke":
            command.add_argument("--out", type=Path, required=True, help="New private file")
    args = parser.parse_args(argv)
    try:
        require_private(args.token_file.parent, directory=True)
        # Lock the directory inode so replacing the file cannot drop the lock.
        fd = os.open(args.token_file.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            identifier = _update(args)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        parser.error("Cannot update credential. Check fingerprint, private paths and file ownership.")
    if identifier:
        print(identifier)


if __name__ == "__main__":
    main()
