"""Phase 18, slice 2: is a tool call inside the workspace?

Computed from the call's path arguments with the same resolution the tools use. Anything that
cannot be resolved counts as outside, so it is asked about.
"""

import json
import subprocess

import pytest
from pydantic import BaseModel

from jarvis.api.http import create_app
from jarvis.approvals.scope import is_outside_workspace
from jarvis.config.models import JarvisConfig, MemoryConfig
from jarvis.config.secrets import SecretManager
from jarvis.core.event_bus import EventBus
from jarvis.tools.base import BaseTool, ToolCategory, ToolResult
from jarvis.tools.filesystem import ListDirectoryTool, ReadFileTool
from jarvis.tools.git import GitTool


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "ws"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("code")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "secret.txt").write_text("outside")
    return root


def outside(tool, workspace, /, **arguments):
    return is_outside_workspace(tool, json.dumps(arguments), [{"path": str(workspace)}])


def test_a_relative_path_inside_the_workspace_is_inside(workspace):
    assert outside(ReadFileTool(), workspace, path="src/app.py") is False


def test_an_absolute_path_inside_the_workspace_is_inside(workspace):
    assert outside(ReadFileTool(), workspace, path=str(workspace / "src" / "app.py")) is False


def test_an_absolute_path_outside_the_workspace_is_outside(workspace):
    target = workspace.parent / "outside" / "secret.txt"
    assert outside(ReadFileTool(), workspace, path=str(target)) is True


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("../outside/secret.txt", True),
        ("src/../../outside/secret.txt", True),
        ("..", True),
        ("src/../src/app.py", False),
    ],
)
def test_dot_dot_is_followed_to_where_it_really_lands(workspace, path, expected):
    assert outside(ReadFileTool(), workspace, path=path) is expected


@pytest.mark.parametrize(
    "input_json",
    [
        "not json",
        '["src/app.py"]',
        "{}",  # the required path is missing
        '{"path": 7}',
        '{"path": ["src/app.py"]}',
        '{"path": "src/\\u0000app.py"}',
        None,
    ],
)
def test_a_call_whose_path_cannot_be_resolved_is_outside(workspace, input_json):
    workspaces = [{"path": str(workspace)}]
    assert is_outside_workspace(ReadFileTool(), input_json, workspaces) is True


@pytest.mark.parametrize("enabled", [[], [{"enabled": 0}]])
def test_without_an_enabled_workspace_nothing_is_inside(workspace, enabled):
    workspaces = [{"path": str(workspace), **extra} for extra in enabled]
    assert is_outside_workspace(ReadFileTool(), '{"path": "src/app.py"}', workspaces) is True


def test_a_default_path_is_judged_like_a_given_one(workspace):
    assert outside(ListDirectoryTool(), workspace) is False
    assert is_outside_workspace(ListDirectoryTool(), "{}", []) is True


def test_an_omitted_optional_path_means_the_workspace_root(workspace):
    tool = GitTool(runner=None)
    assert outside(tool, workspace, operation="status") is False
    assert outside(tool, workspace, operation="diff", path="../outside") is True
    assert is_outside_workspace(tool, '{"operation": "status"}', []) is True


class NoPaths(BaseModel):
    text: str = ""


class PathlessTool(BaseTool):
    path_arguments = ()

    def __init__(self) -> None:
        super().__init__("pathless", "Takes no paths.", ToolCategory.READ_ONLY)

    def get_input_schema(self) -> type[BaseModel]:
        return NoPaths

    async def execute(self, **kwargs):
        return ToolResult(success=True)


class UndeclaredTool(PathlessTool):
    path_arguments = None


def test_a_tool_that_takes_no_paths_is_inside(workspace):
    assert outside(PathlessTool(), workspace, text="../..") is False
    assert is_outside_workspace(PathlessTool(), "{}", []) is False


def test_a_tool_that_does_not_declare_its_paths_is_outside(workspace):
    assert outside(UndeclaredTool(), workspace) is True


@pytest.mark.posix
@pytest.mark.parametrize(
    ("path", "expected"),
    [("link_out", True), ("link_out/secret.txt", True), ("link_in/app.py", False)],
)
def test_a_symlink_is_judged_by_where_it_points(workspace, path, expected):
    (workspace / "link_out").symlink_to(workspace.parent / "outside", target_is_directory=True)
    (workspace / "link_in").symlink_to(workspace / "src", target_is_directory=True)
    assert outside(ReadFileTool(), workspace, path=path) is expected


@pytest.mark.windows
@pytest.mark.parametrize(
    ("path", "expected"),
    [("link_out", True), ("link_out/secret.txt", True), ("link_in/app.py", False)],
)
def test_a_junction_is_judged_by_where_it_points(workspace, path, expected):
    junctions = {"link_out": workspace.parent / "outside", "link_in": workspace / "src"}
    for link, target in junctions.items():
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(workspace / link), str(target)],
            capture_output=True,
            text=True,
        )
        assert made.returncode == 0, made.stdout + made.stderr
    assert outside(ReadFileTool(), workspace, path=path) is expected


def test_every_registered_tool_declares_its_path_arguments(tmp_path):
    app = create_app(
        config=JarvisConfig(memory=MemoryConfig(database_path=tmp_path / "db.sqlite")),
        secret_manager=SecretManager({"JARVIS_API_TOKEN": "test-token"}, use_keyring=False),
        event_bus=EventBus(),
        database_path=tmp_path / "db.sqlite",
    )
    registry = app.state.task_queue._tool_executor._registry
    declared = {tool.name: tool.path_arguments for tool in registry.list_tools()}

    assert declared == {
        "read_file": ("path",),
        "list_directory": ("path",),
        "write_file": ("path",),
        "patch_file": ("path",),
        "delete_file": ("path",),
        "restore_file": ("workspace_path",),
        "git": ("path",),
        "test": ("target",),
        "build": (),
        "command": None,  # arbitrary arguments: never judged to be inside
        "search_memory": (),
        "create_memory_proposal": (),
        "get_task_status": (),
    }


@pytest.mark.windows
@pytest.mark.parametrize(
    "path",
    [
        r"\\server\share\file.txt",
        "//server/share/file.txt",
        r"\\?\C:\Windows\win.ini",
        r"\\.\PhysicalDrive0",
    ],
)
def test_a_network_or_device_path_is_outside_without_being_touched(workspace, path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("a network or device path must not be resolved")

    monkeypatch.setattr("jarvis.approvals.scope.resolve_in_workspace", forbidden)
    assert outside(ReadFileTool(), workspace, path=path) is True
