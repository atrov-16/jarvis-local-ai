"""Phase 18, slice 3: which approval tier a tool call falls in.

Auto: read-only inside the workspace. Batch: `write_file` and `patch_file` inside the
workspace. Always ask: everything else.
"""

import json

import pytest
from pydantic import BaseModel, ValidationError

from jarvis.approvals.broker import ApprovalBroker
from jarvis.approvals.models import ApprovalActionType, ProposedAction, RiskLevel, Tier
from jarvis.approvals.tiers import TierPolicy
from jarvis.config.models import ApprovalsConfig
from jarvis.core.event_bus import EventBus
from jarvis.tools.base import BaseTool, ToolCategory, ToolResult
from jarvis.tools.build_runner import BuildTool
from jarvis.tools.filesystem import (
    DeleteFileTool,
    ListDirectoryTool,
    PatchFileTool,
    ReadFileTool,
    RestoreFileTool,
    WriteFileTool,
)
from jarvis.tools.generic_command import GenericCommandTool
from jarvis.tools.git import GitTool
from jarvis.tools.memory import CreateMemoryProposalTool, SearchMemoryTool
from jarvis.tools.tasks import GetTaskStatusTool
from jarvis.tools.test_runner import TestTool


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "ws"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("code")
    (tmp_path / "outside").mkdir()
    return root


async def assess(tool, workspace, /, overrides=None, **arguments):
    policy = TierPolicy(ApprovalBroker(uow=None, event_bus=EventBus()), overrides)
    action = ProposedAction(
        action_type=ApprovalActionType.TOOL, summary="call", action_json=json.dumps(arguments)
    )
    return await policy.assess(action, tool, [{"path": str(workspace)}])


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [(ReadFileTool(), {"path": "src/app.py"}), (ListDirectoryTool(), {})],
)
async def test_reading_inside_the_workspace_is_automatic(workspace, tool, arguments):
    result = await assess(tool, workspace, **arguments)
    assert (result.tier, result.risk_level) == (Tier.AUTO, RiskLevel.LOW)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (WriteFileTool(), {"path": "src/new.py", "content": "x"}),
        (PatchFileTool(), {"path": "src/app.py", "hunks": [{"search": "code", "replace": "x"}]}),
    ],
)
async def test_editing_inside_the_workspace_can_be_batched(workspace, tool, arguments):
    result = await assess(tool, workspace, **arguments)
    assert (result.tier, result.risk_level) == (Tier.BATCH, RiskLevel.HIGH)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (SearchMemoryTool(), {"query": "x"}),
        (GetTaskStatusTool(), {}),
        (GitTool(runner=None), {"operation": "status"}),
        (GitTool(runner=None), {"operation": "log"}),
        (GitTool(runner=None), {"operation": "diff", "path": "src/app.py"}),
    ],
)
async def test_other_read_only_calls_are_automatic(workspace, tool, arguments):
    assert (await assess(tool, workspace, **arguments)).tier is Tier.AUTO


class ExternalTool(BaseTool):
    path_arguments = ()

    def __init__(self, name: str = "fetch", category: ToolCategory = ToolCategory.EXTERNAL):
        super().__init__(name, "Reaches out.", category)

    def get_input_schema(self) -> type[BaseModel]:
        return BaseModel

    async def execute(self, **kwargs):
        return ToolResult(success=True)


class RenamedWriteTool(WriteFileTool):
    """Not the plain write: it could do anything on top of it."""


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (DeleteFileTool(), {"path": "src/app.py"}),
        (RestoreFileTool(), {"trash_id": "t", "workspace_path": "."}),
        (GenericCommandTool(runner=None), {"binary": "ls", "args": []}),
        (TestTool(runner=None), {}),
        (BuildTool(runner=None), {}),
        (CreateMemoryProposalTool(), {"content": "x"}),
        (ExternalTool(), {}),
        (ExternalTool("write_file", ToolCategory.MUTATING), {}),
        (RenamedWriteTool(), {"path": "src/new.py", "content": "x"}),
    ],
)
async def test_everything_else_is_always_asked(workspace, tool, arguments):
    assert (await assess(tool, workspace, **arguments)).tier is Tier.ALWAYS_ASK


@pytest.mark.parametrize(
    "arguments",
    [
        {"operation": "add"},
        {"operation": "commit"},
        {"operation": "checkout"},
        {"operation": "merge"},
        {"operation": "push"},
        {"operation": "pull"},
        {"operation": "rebase"},
        {},
    ],
)
async def test_git_writes_push_and_unknown_operations_are_always_asked(workspace, arguments):
    result = await assess(GitTool(runner=None), workspace, **arguments)
    assert (result.tier, result.risk_level) == (Tier.ALWAYS_ASK, RiskLevel.HIGH)


@pytest.mark.parametrize(
    ("override", "tool", "arguments", "expected"),
    [
        (Tier.BATCH, ReadFileTool(), {"path": "src/app.py"}, Tier.BATCH),
        (Tier.ALWAYS_ASK, ReadFileTool(), {"path": "src/app.py"}, Tier.ALWAYS_ASK),
        (Tier.ALWAYS_ASK, WriteFileTool(), {"path": "a", "content": ""}, Tier.ALWAYS_ASK),
        (Tier.BATCH, WriteFileTool(), {"path": "a", "content": ""}, Tier.BATCH),
    ],
)
async def test_config_can_make_a_tier_stricter(workspace, override, tool, arguments, expected):
    result = await assess(tool, workspace, {tool.name: override}, **arguments)
    assert result.tier is expected


@pytest.mark.parametrize(
    ("override", "tool", "arguments", "derived"),
    [
        (Tier.AUTO, WriteFileTool(), {"path": "a", "content": ""}, Tier.BATCH),
        (Tier.AUTO, DeleteFileTool(), {"path": "a"}, Tier.ALWAYS_ASK),
        (Tier.BATCH, DeleteFileTool(), {"path": "a"}, Tier.ALWAYS_ASK),
        (Tier.AUTO, GitTool(runner=None), {"operation": "push"}, Tier.ALWAYS_ASK),
        (Tier.AUTO, ReadFileTool(), {"path": "../outside/x"}, Tier.ALWAYS_ASK),
        (Tier.BATCH, ReadFileTool(), {"path": ".env"}, Tier.ALWAYS_ASK),
    ],
)
async def test_a_config_override_that_loosens_a_tier_is_ignored_and_logged(
    workspace, caplog, override, tool, arguments, derived
):
    result = await assess(tool, workspace, {tool.name: override}, **arguments)

    assert result.tier is derived
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(tool.name in w and override.value in w for w in warnings), warnings


def test_the_config_takes_a_tier_per_tool_and_rejects_unknown_tiers():
    config = ApprovalsConfig.model_validate({"tiers": {"read_file": "always_ask"}})

    assert config.tiers == {"read_file": Tier.ALWAYS_ASK}
    assert ApprovalsConfig().tiers == {}
    with pytest.raises(ValidationError):
        ApprovalsConfig.model_validate({"tiers": {"read_file": "never_ask"}})


def path_calls(path):
    """The calls that would be automatic or batched if `path` were ordinary content."""
    return [
        (ReadFileTool(), {"path": path}),
        (ListDirectoryTool(), {"path": path}),
        (GitTool(runner=None), {"operation": "diff", "path": path}),
        (WriteFileTool(), {"path": path, "content": "x"}),
        (PatchFileTool(), {"path": path, "hunks": [{"search": "a", "replace": "b"}]}),
    ]


@pytest.fixture
def secrets(workspace):
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("config")
    (workspace / ".env").write_text("K=1")
    return workspace


async def assert_always_asked(secrets, path):
    for tool, arguments in path_calls(path):
        result = await assess(tool, secrets, **arguments)
        assert result.tier is Tier.ALWAYS_ASK, f"{tool.name} {path!r} was {result.tier.value}"


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        ".ENV",
        ".env.local",
        "src/.env",
        ".git",
        ".git/",
        ".git/config",
        ".GIT/config",
        "src/../.git/config",
        ".jarvis/memory.sqlite",
        ".jarvis_backups",
    ],
)
async def test_protected_content_is_never_automatic_or_batched(secrets, path):
    await assert_always_asked(secrets, path)


async def test_an_env_template_is_ordinary_content(workspace):
    result = await assess(ReadFileTool(), workspace, path=".env.example")
    assert result.tier is Tier.AUTO


@pytest.mark.windows
@pytest.mark.parametrize(
    "path",
    [
        ".env::$DATA",
        ".env ",
        ".env.",
        ".git./config",
        ".git::$INDEX_ALLOCATION/config",
        "src/app.py:stream",
        "GIT~1",
        "GIT~1/config",
        "git~1/hooks/pre-commit",
        "ENV~1",
        "src/ENV~1",
        "NOTYET~2.TXT",
    ],
)
async def test_ntfs_aliases_of_protected_names_are_never_automatic_or_batched(secrets, path):
    await assert_always_asked(secrets, path)


@pytest.mark.windows
@pytest.mark.parametrize(
    "path", ["GIT~1 /config", "GIT~1./config", "ENV~1 ", "ENV~1. .", "ENV~1.LOC "]
)
async def test_a_short_name_with_trailing_dots_or_spaces_is_still_one(workspace, path):
    # Nothing to expand here, so only the shape of the name can give it away.
    await assert_always_asked(workspace, path)


@pytest.mark.windows
async def test_a_tilde_that_is_not_a_short_name_is_ordinary_content(workspace):
    result = await assess(ReadFileTool(), workspace, path="src/~notes-from-monday~.txt")
    assert result.tier is Tier.AUTO


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (ReadFileTool(), {"path": "../outside/secret.txt"}),
        (ListDirectoryTool(), {"path": ".."}),
        (WriteFileTool(), {"path": "../outside/new.txt", "content": "x"}),
        (PatchFileTool(), {"path": "../outside/new.txt", "hunks": []}),
        (WriteFileTool(), {"path": "src/new.py"}),  # arguments the tool would reject
    ],
)
async def test_outside_the_workspace_is_always_asked(workspace, tool, arguments):
    result = await assess(tool, workspace, **arguments)
    assert (result.tier, result.risk_level) == (Tier.ALWAYS_ASK, RiskLevel.HIGH)
