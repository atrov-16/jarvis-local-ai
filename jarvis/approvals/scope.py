"""Whether a tool call stays inside the workspace, judged from its path arguments.

This only decides how a call is approved. The tools still enforce the path policy
themselves when they run.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from typing import Any

from jarvis.tools.base import BaseTool
from jarvis.tools.path_policy import authorize_path

LOG = logging.getLogger(__name__)

# The shape of an NTFS 8.3 alias (GIT~1, ENV~1, NOTYET~2.TXT). One that does not exist yet,
# or that Windows did not expand, may still come to name a protected entry.
_SHORT_NAME = re.compile(r"[^.]{0,7}~\d{1,6}(\.[^.]{0,3})?")


def is_outside_workspace(
    tool: BaseTool, input_json: str | None, workspaces: list[dict[str, Any]]
) -> bool:
    """True unless every path the call names is ordinary content of an enabled workspace.

    Protected content (secrets, VCS, Jarvis data) is not ordinary content. The answer is also
    True whenever it cannot be told: the tool does not declare its path arguments, the
    arguments are ones the tool would reject, or a path does not resolve.
    """
    declared = getattr(tool, "path_arguments", None)
    if declared is None:
        return True
    if not declared:
        return False
    try:
        # Validated as the executor does it, so defaults and types match what the tool gets.
        inputs = tool.get_input_schema()(**json.loads(input_json or "{}"))
        for name in declared:
            _require_inside(getattr(inputs, name), workspaces)
    except Exception as error:  # Whatever went wrong, the call was not shown to be inside.
        LOG.info("Call to %s is not inside a workspace: %s", tool.name, error)
        return True
    return False


def _require_inside(path: str | None, workspaces: list[dict[str, Any]]) -> None:
    """Raise unless `path` is ordinary content of a workspace. An omitted path means its
    root."""
    if path is None:
        path = "."
    if sys.platform == "win32" and path.replace("/", "\\").startswith("\\\\"):
        # Resolving a UNC or device path would reach the network or the device.
        raise PermissionError(f"Network and device paths are never inside: {path}")
    authorized = authorize_path(path, workspaces)
    if sys.platform == "win32" and any(
        # Win32 ignores trailing dots and spaces, so "GIT~1 " is the same alias.
        _SHORT_NAME.fullmatch(part.rstrip(" ."))
        for part in authorized.path.relative_to(authorized.root).parts
    ):
        raise PermissionError(f"Looks like a short-name alias: {path}")
