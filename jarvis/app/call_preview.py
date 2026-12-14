"""What the CLI shows of a tool call before the user approves or denies it.

`describe_call` turns a call's tool name and stored JSON arguments into labelled lines
`(kind, text)`; the caller colours them by kind (`add`, `del`, `meta`, `plain`). Nothing is cut
off: the user must see everything they are about to approve. A file edit (`patch_file`) is shown
as a diff. A whole-file `write_file` is shown from the preview snapshotted when the user was
asked: a diff against the file it overwrites, or every line of a new file. The text is plain: it
is printed literally, never as console markup.
"""

from __future__ import annotations

import json
from typing import Any

Line = tuple[str, str]


def describe_call(
    tool_name: str | None, input_json: str | None, preview: dict[str, Any] | None = None
) -> list[Line]:
    """The labelled lines for a call. `preview` is the step's snapshot, if it has one.

    Control characters in the model's text are shown as escapes such as `\\x1b`, never passed
    to the terminal, which could use them to redraw the preview as something other than what is
    stored and about to be approved."""
    return [(kind, _visible(text)) for kind, text in _describe(tool_name, input_json, preview)]


def _visible(text: str) -> str:
    return "".join(ch if ch.isprintable() else _escape(ch) for ch in text)


def _escape(ch: str) -> str:
    code = ord(ch)
    if code <= 0xFF:
        return f"\\x{code:02x}"
    return f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}"


def _describe(
    tool_name: str | None, input_json: str | None, preview: dict[str, Any] | None
) -> list[Line]:
    if not input_json:
        return [("meta", "(no arguments)")]
    try:
        args = json.loads(input_json)
    except json.JSONDecodeError:
        return [("meta", f"input: {input_json}")]
    if not isinstance(args, dict):
        return [("meta", f"input: {input_json}")]
    if not args:
        return [("meta", "(no arguments)")]

    if tool_name == "patch_file":
        lines = _patch_lines(args)
        if lines is not None:
            return lines
    elif tool_name == "write_file" and isinstance(args.get("content"), str):
        return _write_lines(args, preview)
    elif tool_name == "generic_command" and isinstance(args.get("args"), list):
        return _command_lines(args)
    return _generic_lines(args)


def _patch_lines(args: dict[str, object]) -> list[Line] | None:
    hunks = args.get("hunks")
    if not isinstance(hunks, list) or not all(
        isinstance(h, dict)
        and isinstance(h.get("search"), str)
        and isinstance(h.get("replace"), str)
        for h in hunks
    ):
        return None
    lines: list[Line] = [("plain", f"path: {args.get('path')}")]
    for number, hunk in enumerate(hunks, start=1):
        lines.append(("meta", f"@@ change {number} of {len(hunks)} @@"))
        lines.extend(("del", f"- {text}") for text in str(hunk["search"]).split("\n"))
        lines.extend(("add", f"+ {text}") for text in str(hunk["replace"]).split("\n"))
    return lines


def _write_lines(args: dict[str, object], preview: dict[str, Any] | None) -> list[Line]:
    body = str(args["content"]).split("\n")
    lines: list[Line] = [("plain", f"path: {args.get('path')}")]
    diff = preview.get("diff") if preview else None
    if preview and preview.get("exists") and isinstance(diff, list):
        lines.append(("meta", "replaces the existing file; the changes:"))
        lines.extend(_diff_line(str(text)) for text in diff)
        return lines
    if preview and not preview.get("exists"):
        lines.append(("meta", f"creates a new file ({len(body)} lines)"))
    else:
        lines.append(
            ("meta", f"writes the whole file ({len(body)} lines); an existing file replaces it")
        )
    lines.extend(("add", f"+ {text}") for text in body)
    return lines


def _diff_line(text: str) -> Line:
    if text.startswith(("---", "+++", "@@")):
        return ("meta", text)
    if text.startswith("+"):
        return ("add", text)
    if text.startswith("-"):
        return ("del", text)
    return ("plain", text)


def _command_lines(args: dict[str, object]) -> list[Line]:
    raw_args = args["args"]
    words = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
    lines: list[Line] = [
        ("plain", f"binary: {args.get('binary')}"),
        ("plain", "args: " + " ".join(words)),
    ]
    for key, value in args.items():
        if key not in ("binary", "args"):
            lines.extend(_value_lines(key, value))
    return lines


def _generic_lines(args: dict[str, object]) -> list[Line]:
    lines: list[Line] = []
    for key, value in args.items():
        lines.extend(_value_lines(key, value))
    return lines


def _value_lines(key: str, value: object) -> list[Line]:
    text = value if isinstance(value, str) else json.dumps(value)
    if "\n" in text:
        return [("plain", f"{key}:"), *(("plain", f"  {part}") for part in text.split("\n"))]
    return [("plain", f"{key}: {text}")]
