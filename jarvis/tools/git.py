"""Git tool for repository-aware developer workflows."""

from __future__ import annotations

import os
from collections.abc import Iterator
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from jarvis.tasks.command_runner import CommandResult, CommandRunner
from jarvis.tools.base import BaseTool, ToolCategory, ToolResult
from jarvis.tools.path_policy import authorize_path, resolve_in_workspace

# Global options for every invocation. status, diff and log run without asking, so nothing a
# repository supplies (a cloned, untrusted project, or files a task has written) may run a
# program, reach the network or write anything.
GIT_SAFE_OPTIONS = [
    "--no-pager",
    "--no-optional-locks",
    "-c", "core.fsmonitor=false",
    "-c", "core.pager=cat",
    "-c", "diff.external=",
    # A folder of ordinary files can pose as a bare repository, with its own config.
    "-c", "safe.bareRepository=explicit",
    # No hooks, and no index refresh (which writes, and runs post-index-change).
    "-c", f"core.hooksPath={os.devnull}",
    "-c", "diff.autoRefreshIndex=false",
    "-c", "log.showSignature=false",
    # A path is a name, never a pattern: ".en?" must not match ".env".
    "--literal-pathspecs",
]
# No transport is allowed: a partial clone would otherwise fetch missing objects on demand,
# running ssh or a remote helper.
GIT_SAFE_ENV = {"GIT_ALLOW_PROTOCOL": "none", "GIT_NO_LAZY_FETCH": "1"}
# `git diff` options that keep it from running programs or looking into other repositories.
DIFF_OPTIONS = ["--no-renames", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all"]
MAX_DIFF_CHARS = 5000
_MAX_ARGUMENT_CHARS = 8000  # per command line (Windows allows 32767 in all)


class GitOperation(str, Enum):
    STATUS = "status"
    DIFF = "diff"
    LOG = "log"
    # Reserved for future use
    ADD = "add"
    COMMIT = "commit"
    CHECKOUT = "checkout"
    MERGE = "merge"
    PUSH = "push"
    PULL = "pull"


# The operations `GitTool.execute` performs; the rest of `GitOperation` is reserved.
SUPPORTED_OPERATIONS = (GitOperation.STATUS, GitOperation.DIFF, GitOperation.LOG)


def _narrow_operation_enum(node: Any, supported: list[str]) -> int:
    """Replace the `GitOperation` enum, wherever the schema states it, with `supported`.
    Returns how many enums were replaced."""
    all_operations = [operation.value for operation in GitOperation]
    replaced = 0
    if isinstance(node, dict):
        if node.get("enum") == all_operations:
            node["enum"] = list(supported)
            replaced += 1
        for value in node.values():
            replaced += _narrow_operation_enum(value, supported)
    elif isinstance(node, list):
        for value in node:
            replaced += _narrow_operation_enum(value, supported)
    return replaced


def _is_readable(path: Path, workspaces: list[dict[str, Any]]) -> bool:
    """Whether the path policy lets a tool read this file."""
    try:
        authorize_path(str(path), workspaces)
    except (OSError, RuntimeError, ValueError):  # PermissionError is an OSError
        return False
    return True


def _argument_batches(names: list[str]) -> Iterator[list[str]]:
    """`names` in groups that each fit on one command line."""
    batch: list[str] = []
    length = 0
    for name in names:
        if batch and length + len(name) > _MAX_ARGUMENT_CHARS:
            yield batch
            batch, length = [], 0
        batch.append(name)
        length += len(name) + 1
    if batch:
        yield batch


class GitToolInput(BaseModel):
    operation: GitOperation = Field(..., description="The Git operation to perform.")
    path: str | None = Field(None, description="Optional file or directory path for diff.")
    limit: int = Field(5, description="Number of log entries to retrieve (max 20).", ge=1, le=20)


class GitTool(BaseTool):
    """Tool for read-only Git repository operations."""

    path_arguments = ("path",)

    def __init__(self, runner: CommandRunner) -> None:
        super().__init__(
            name="git",
            description="Performs read-only Git operations like status, diff, and log.",
            category=ToolCategory.READ_ONLY,
        )
        self._runner = runner

    def get_input_schema(self) -> type[BaseModel]:
        return GitToolInput

    def llm_input_schema(self) -> dict[str, Any]:
        """Advertise only the operations `execute` performs. `GitOperation` also names
        reserved write operations; offering those to the model invites calls that can only
        fail."""
        schema = GitToolInput.model_json_schema()
        supported = [operation.value for operation in SUPPORTED_OPERATIONS]
        narrowed = _narrow_operation_enum(schema, supported)
        if narrowed != 1:
            raise RuntimeError(
                f"Expected exactly one GitOperation enum in the git tool schema, found {narrowed}."
            )
        return schema

    async def execute(self, **kwargs: Any) -> ToolResult:
        try:
            workspaces = kwargs.get("workspaces", [])
            operation = kwargs["operation"]
            
            # 1. Resolve and Validate Workspace
            # We use a default relative path "." if no path provided, 
            # but we need a validated path to anchor the Git commands.
            target_path_str = kwargs.get("path") or "."
            
            cwd = resolve_in_workspace(".", workspaces).path
            
            if not (cwd / ".git").exists():
                # Check parents if not at root
                is_repo = False
                for parent in cwd.parents:
                    if (parent / ".git").exists():
                        is_repo = True
                        break
                if not is_repo:
                    return ToolResult(success=False, error="Target path is not part of a Git repository.")

            # 2. Dispatch Operation
            task_id = kwargs.get("task_id")
            if operation not in SUPPORTED_OPERATIONS:
                return ToolResult(success=False, error=f"Operation '{operation}' is reserved or not supported.")

            diff_path = None
            if operation == GitOperation.DIFF and kwargs.get("path"):
                # Must be inside the workspace and not protected; passed after `--` so
                # it can never be read as an option.
                diff_path = str(authorize_path(kwargs["path"], workspaces).path)
            # Outside a repository `git diff` compares arbitrary files, so make sure git
            # accepts this one before anything else.
            found = await self._git(["rev-parse", "--git-dir", "--"], cwd, task_id, GIT_SAFE_ENV)
            if found.exit_code != 0:
                name = GitOperation(operation).value
                return ToolResult(
                    success=False, error=f"Git {name} failed: {found.stderr.strip()}"
                )
            env = await self._environment(cwd, task_id)
            if operation == GitOperation.STATUS:
                return await self._do_status(cwd, env, task_id)
            if operation == GitOperation.DIFF:
                return await self._do_diff(cwd, diff_path, workspaces, env, task_id)
            return await self._do_log(cwd, kwargs.get("limit", 5), env, task_id)

        except Exception as e:
            return ToolResult(success=False, error=str(e))

    async def _git(
        self, args: list[str], cwd: Path, task_id: str | None, env: dict[str, str]
    ) -> CommandResult:
        return await self._runner.run(
            "git", [*GIT_SAFE_OPTIONS, *args], cwd=cwd, env=env, task_id=task_id
        )

    async def _environment(self, cwd: Path, task_id: str | None) -> dict[str, str]:
        """The environment for this repository: it switches off every filter driver the
        repository's own config defines, because status and diff run them. Filters from the
        user's own config (git-lfs, say) stay."""
        found = await self._git(
            ["config", "--null", "--show-scope", "--name-only", "--get-regexp", "--", r"^filter\."],
            cwd,
            task_id,
            GIT_SAFE_ENV,
        )
        if found.exit_code not in (0, 1):  # 1: nothing matched
            raise RuntimeError(f"Git failed: {found.stderr.strip()}")
        fields = found.stdout.split("\0")
        drivers = sorted(
            {
                key[len("filter.") : key.rindex(".")]
                for scope, key in zip(fields[::2], fields[1::2], strict=False)
                if scope in ("local", "worktree") and key.count(".") >= 2
            }
        )
        overrides = [
            (f"filter.{driver}.{setting}", value)
            for driver in drivers
            for setting, value in (
                ("clean", ""), ("smudge", ""), ("process", ""), ("required", "false")
            )
        ]
        env = dict(GIT_SAFE_ENV)
        # Passed as separate variables: a driver name may contain "=", which `-c` would split.
        env["GIT_CONFIG_COUNT"] = str(len(overrides))
        for index, (key, value) in enumerate(overrides):
            env[f"GIT_CONFIG_KEY_{index}"] = key
            env[f"GIT_CONFIG_VALUE_{index}"] = value
        return env

    async def _do_status(
        self, cwd: Path, env: dict[str, str], task_id: str | None = None
    ) -> ToolResult:
        # Branch detection
        branch_res = await self._git(["branch", "--show-current"], cwd, task_id, env)
        if branch_res.exit_code != 0:
            error = f"Git status failed: {branch_res.stderr.strip()}"
            return ToolResult(success=False, error=error)
        branch = branch_res.stdout.strip() or "DETACHED"

        # Porcelain status for counts, of the workspace only
        status_res = await self._git(
            ["status", "--porcelain=v1", "--ignore-submodules=all", "--", "."], cwd, task_id, env
        )
        if status_res.exit_code != 0:
            error = f"Git status failed: {status_res.stderr.strip()}"
            return ToolResult(success=False, error=error)
        lines = status_res.stdout.splitlines()
        
        modified = 0
        untracked = 0
        staged = 0
        for line in lines:
            if line.startswith("??"):
                untracked += 1
            elif line[1] in ("M", "D"): # Unstaged
                modified += 1
            elif line[0] in ("M", "A", "D", "R", "C"): # Staged
                staged += 1

        is_dirty = len(lines) > 0
        
        summary = {
            "branch": branch,
            "is_dirty": is_dirty,
            "modified_count": modified,
            "untracked_count": untracked,
            "staged_count": staged,
            "summary_text": f"Branch: {branch} | State: {'Dirty' if is_dirty else 'Clean'} ({modified} mod, {untracked} untracked, {staged} staged)"
        }
        
        return ToolResult(success=True, data=summary)

    async def _do_diff(
        self,
        cwd: Path,
        file_path: str | None,
        workspaces: list[dict[str, Any]],
        env: dict[str, str],
        task_id: str | None = None,
    ) -> ToolResult:
        # git alone would show protected files, and files outside a workspace that is a folder
        # of a larger repository. So list what changed under the workspace first, and show
        # only the files the path policy lets a tool read.
        listed = await self._git(
            ["diff", "--name-only", "-z", "--relative", *DIFF_OPTIONS, "--", file_path or "."],
            cwd,
            task_id,
            env,
        )
        if listed.exit_code != 0:
            return ToolResult(success=False, error=f"Git diff failed: {listed.stderr.strip()}")
        names = [
            name
            for name in listed.stdout.split("\0")
            if name and _is_readable(cwd / name, workspaces)
        ]

        output = ""
        for batch in _argument_batches(names):
            res = await self._git(
                ["diff", "--no-color", *DIFF_OPTIONS, "--", *batch], cwd, task_id, env
            )
            if res.exit_code != 0:
                return ToolResult(success=False, error=f"Git diff failed: {res.stderr.strip()}")
            output += res.stdout
            if len(output) > MAX_DIFF_CHARS:
                # Truncation is handled by to_summary, but we want structured data here
                output = (
                    output[:MAX_DIFF_CHARS]
                    + f"\n\n... [Diff truncated at {MAX_DIFF_CHARS} chars] ..."
                )
                break

        if not output:
            return ToolResult(success=True, data={"diff": "", "message": "No changes found."})
        return ToolResult(success=True, data={"diff": output})

    async def _do_log(
        self, cwd: Path, limit: int, env: dict[str, str], task_id: str | None = None
    ) -> ToolResult:
        limit = min(max(1, limit), 20)
        args = ["log", f"-n{limit}", "--oneline", "--no-color", "--no-show-signature"]
        if not (cwd / ".git").exists():
            # A folder of a larger repository: only the commits that touched it.
            args += ["--", "."]
        res = await self._git(args, cwd, task_id, env)

        if res.exit_code != 0:
            return ToolResult(success=False, error=f"Git log failed: {res.stderr}")
            
        return ToolResult(success=True, data={"log": res.stdout.strip()})
