"""The git tool runs without asking (it is read-only), so it must not run programs that a
repository supplies, and must not show what the path policy hides.
"""

import os
import subprocess
import time

import pytest

from jarvis.tasks.command_runner import CommandRunner
from jarvis.tools.git import GitTool


def git(repo, *args, stdin=None):
    done = subprocess.run(
        ["git", *args],
        cwd=repo,
        input=stdin.encode() if stdin else None,
        check=True,
        capture_output=True,
    )
    return done.stdout.decode().strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "project").mkdir(parents=True)
    git(root, "init")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test User")
    git(root, "config", "core.autocrlf", "false")
    return root


def commit(repo, message, files):
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(text.encode())
    git(repo, "add", "--all")
    git(repo, "commit", "-m", message)


async def run(workspace, operation, **arguments):
    return await GitTool(CommandRunner()).execute(
        operation=operation, workspaces=[{"path": str(workspace)}], **arguments
    )


async def run_all(workspace):
    return [await run(workspace, operation) for operation in ("status", "diff", "log")]


# --- Programs a repository supplies -------------------------------------------------------


def program(repo, name, marker):
    """A shell script that leaves `marker` behind when anything runs it."""
    script = repo / name
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_bytes(f"#!/bin/sh\necho ran >> '{marker.as_posix()}'\ncat\n".encode())
    script.chmod(0o755)
    return script


async def test_a_folder_posing_as_a_bare_repository_is_not_used(repo, tmp_path):
    marker = tmp_path / "marker"
    commit(repo, "first", {"a.txt": "a"})
    fake = repo / "project"
    # Ordinary files, all writable through write_file: HEAD names a commit that is "missing",
    # so git would fetch it with the configured ssh command.
    (fake / "HEAD").write_bytes(b"1" * 40 + b"\n")
    (fake / "config").write_text(
        "[core]\n\trepositoryformatversion = 1\n\tbare = false\n\tworktree = .\n"
        f"\tsshCommand = \"echo ran >> '{marker.as_posix()}'; false\"\n"
        "[extensions]\n\tpartialClone = origin\n"
        '[remote "origin"]\n\turl = ssh://probe.invalid/x\n\tpromisor = true\n'
    )
    (fake / "objects").mkdir()
    (fake / "refs").mkdir()

    results = await run_all(fake)

    assert not marker.exists()
    for result in results:
        assert not result.success, result.data
        assert "bare repository" in result.error


async def test_a_partial_clone_never_fetches(repo, tmp_path):
    marker = tmp_path / "marker"
    commit(repo, "first", {"a.txt": "a"})
    git(repo, "config", "core.repositoryformatversion", "1")
    git(repo, "config", "extensions.partialClone", "origin")
    git(repo, "config", "remote.origin.url", "ssh://probe.invalid/x")
    git(repo, "config", "remote.origin.promisor", "true")
    git(repo, "config", "core.sshCommand", f"echo ran >> '{marker.as_posix()}'; false")
    (repo / ".git" / "HEAD").write_bytes(b"1" * 40 + b"\n")  # a commit that is not here

    await run_all(repo)

    assert not marker.exists()


@pytest.mark.parametrize("driver", ["probe", "pro.be=x"])
async def test_a_filter_from_the_repository_config_does_not_run(repo, tmp_path, driver):
    marker = tmp_path / "marker"
    commit(repo, "first", {".gitattributes": f"*.txt filter={driver}\n", "a.txt": "a"})
    script = program(repo, ".git/probe.sh", marker)
    with (repo / ".git" / "config").open("ab") as config:
        command = f"sh '{script.as_posix()}'"
        config.write(f'[filter "{driver}"]\n\tclean = "{command}"\n\trequired = true\n'.encode())
    (repo / "a.txt").write_bytes(b"changed")

    status, diff, log = await run_all(repo)

    assert not marker.exists()
    assert status.success, status.error
    assert diff.success and "+changed" in diff.data["diff"], diff.error
    assert log.success, log.error


async def test_a_hook_from_the_repository_does_not_run(repo, tmp_path):
    marker = tmp_path / "marker"
    commit(repo, "first", {"a.txt": "a"})
    program(repo, ".husky/post-index-change", marker)
    git(repo, "config", "core.hooksPath", ".husky")
    later = time.time() + 100
    os.utime(repo / "a.txt", (later, later))  # same content, stale index entry
    index = (repo / ".git" / "index").read_bytes()

    await run_all(repo)

    assert not marker.exists()
    assert (repo / ".git" / "index").read_bytes() == index  # reading does not write


async def test_checking_a_signature_does_not_run_the_configured_program(repo, tmp_path):
    marker = tmp_path / "marker"
    commit(repo, "first", {"a.txt": "a"})
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    signed = (
        f"tree {tree}\n"
        "author A <a@example.com> 1700000000 +0000\n"
        "committer A <a@example.com> 1700000000 +0000\n"
        "gpgsig -----BEGIN PGP SIGNATURE-----\n \n abc\n -----END PGP SIGNATURE-----\n"
        "\nsigned\n"
    )
    new = git(repo, "hash-object", "-t", "commit", "-w", "--stdin", stdin=signed)
    git(repo, "update-ref", "HEAD", new)
    script = program(repo, ".git/gpg.sh", marker)
    git(repo, "config", "log.showSignature", "true")
    git(repo, "config", "gpg.program", script.as_posix())

    result = await run(repo, "log")

    assert not marker.exists()
    assert result.success and "signed" in result.data["log"], result.error


# --- What the path policy hides -----------------------------------------------------------


@pytest.fixture
def secrets(repo):
    commit(
        repo,
        "first",
        {
            "outside.txt": "o",
            "project/.env": "K=1",
            "project/.env.example": "K=",
            "project/app.py": "a",
        },
    )
    commit(repo, "only touches outside work", {"outside.txt": "o2"})
    (repo / "outside.txt").write_bytes(b"OUTSIDE-SECRET")
    (repo / "project" / ".env").write_bytes(b"K=ENV-SECRET")
    (repo / "project" / ".env.example").write_bytes(b"K=template")
    (repo / "project" / "app.py").write_bytes(b"changed")
    return repo


@pytest.mark.parametrize("arguments", [{}, {"path": "."}])
async def test_diff_leaves_out_protected_files(secrets, arguments):
    result = await run(secrets, "diff", **arguments)

    assert result.success, result.error
    assert "+changed" in result.data["diff"]
    assert "+K=template" in result.data["diff"]
    assert "ENV-SECRET" not in result.data["diff"]


@pytest.mark.parametrize("pattern", ["[.]env", ".en?", ".e*", ":(glob)**/.env"])
async def test_a_diff_path_is_a_name_not_a_pattern(secrets, pattern):
    result = await run(secrets / "project", "diff", path=pattern)

    assert "ENV-SECRET" not in str(result.data)


async def test_a_workspace_inside_a_repository_sees_only_itself(secrets):
    workspace = secrets / "project"

    status, diff, log = await run_all(workspace)

    assert "+changed" in diff.data["diff"]
    assert "OUTSIDE-SECRET" not in diff.data["diff"]
    assert "ENV-SECRET" not in diff.data["diff"]
    assert "first" in log.data["log"]
    assert "outside work" not in log.data["log"]
    assert status.data["modified_count"] == 3  # not outside.txt


async def test_a_diff_with_only_protected_changes_reports_none(repo):
    commit(repo, "first", {".env": "K=1"})
    (repo / ".env").write_bytes(b"K=ENV-SECRET")

    result = await run(repo, "diff")

    assert result.success, result.error
    assert result.data == {"diff": "", "message": "No changes found."}


async def test_a_diff_of_many_files_is_complete_up_to_the_limit(repo):
    names = {f"{'long-file-name-' * 8}{index:03}.txt": "a" for index in range(120)}
    commit(repo, "first", names)
    for name in names:
        (repo / name).write_bytes(b"b")

    result = await run(repo, "diff")

    assert result.success, result.error
    assert "Diff truncated" in result.data["diff"]
