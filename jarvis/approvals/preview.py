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
    if not path.is_file():
        return {"path": str(path), "exists": False, "sha256": None, "diff": None}
    old = path.read_bytes()
    return {
        "path": str(path),
        "exists": True,
        "sha256": hashlib.sha256(old).hexdigest(),
        "diff": _diff(path, old, new),
    }


def _diff(path: Path, old: bytes, new: bytes) -> list[str] | None:
    if len(old) > MAX_DIFF_BYTES or len(new) > MAX_DIFF_BYTES:
        return None
    try:
        old_text = old.decode("utf-8")
    except UnicodeDecodeError:
        return None  # Not text: shown as a whole-file write.
    return list(
        difflib.unified_diff(
            old_text.splitlines(),
            new.decode("utf-8").splitlines(),
            fromfile=path.name,
            tofile=path.name,
            lineterm="",
        )
    )

