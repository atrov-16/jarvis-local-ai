"""What the user is shown of a call when they are asked about it, snapshotted at that moment.

For a `write_file` call the file it would overwrite is read once: its SHA-256 (or that it does
not exist) and a diff of what the write changes. The snapshot is stored with the approval
request and never recomputed, so every client shows the same thing. When the approved write
runs, the file must still be what the snapshot recorded (decision 6): `WriteFileTool` checks
that against `expected_base`.
"""

from __future__ import annotations

import difflib
import hashlib
import json
from pathlib import Path
from typing import Any

from jarvis.tools.base import BaseTool
from jarvis.tools.filesystem import WriteFileTool
from jarvis.tools.path_policy import authorize_path

# Above this size (old or new content), the diff is left out; the hash is still recorded.
MAX_DIFF_BYTES = 1_000_000


def snapshot(
    tool: BaseTool, input_json: str | None, workspaces: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """The preview of a call, or None if the call has none beyond its arguments.

    Only `write_file` has one. A write whose path does not resolve inside a workspace gets
    none: the tool refuses that path anyway."""
    if type(tool) is not WriteFileTool:
        return None
    try:
        args = json.loads(input_json or "{}")
        path = authorize_path(str(args["path"]), workspaces).path
        content = str(args["content"])
    except Exception:
        return None
    new = content.encode("utf-8")
    try:
        if not path.is_file():
            return {"path": str(path), "exists": False, "sha256": None, "diff": None}
        digest, size = _sha256(path)
        old = path.read_bytes() if size <= MAX_DIFF_BYTES else None
    except OSError:
        # Unreadable (permissions, a lock): no snapshot. An approved write without one is
        # not run, so the call fails on its own instead of failing the task.
        return None
    return {
        "path": str(path),
        "exists": True,
        "sha256": digest,
        "diff": _diff(path, old, new) if old is not None else None,
    }


def _sha256(path: Path) -> tuple[str, int]:
    """The file's SHA-256 and size, read in chunks so a large file is not held in memory."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _diff(path: Path, old: bytes, new: bytes) -> list[str] | None:
    """A unified diff that also shows line-ending changes: a `\\r` stays in the line (the CLI
    shows it as `\\x0d`), and a last line without a newline is marked as in `git diff`."""
    if len(old) > MAX_DIFF_BYTES or len(new) > MAX_DIFF_BYTES:
        return None
    try:
        old_text = old.decode("utf-8")
    except UnicodeDecodeError:
        return None  # Not text: shown as a whole-file write.
    lines = []
    for line in difflib.unified_diff(
        old_text.splitlines(keepends=True),
        new.decode("utf-8").splitlines(keepends=True),
        fromfile=path.name,
        tofile=path.name,
        lineterm="",
    ):
        if line.startswith(("---", "+++", "@@")):
            lines.append(line.rstrip("\n"))
        elif line.endswith("\n"):
            lines.append(line[:-1])
        else:
            lines.append(line)
            lines.append("\\ No newline at end of file")
    return lines
