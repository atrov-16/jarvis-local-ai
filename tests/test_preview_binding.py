"""Phase 18, slice 5: the preview is snapshotted when the user is asked, and bound to the call.

When a `write_file` call is put in front of the user, the file it would overwrite is read once:
its SHA-256 and a diff of what the write changes are stored in the `approval_requested` event.
That snapshot is what clients show, and it is never recomputed. When the approved write runs,
the file must still be what the user was shown: if it changed (or appeared, or vanished) in
between, the write is refused and nothing is written.
"""

import hashlib
import json
import sqlite3
import time

import pytest
from _agent_helpers import ScriptedModel, text_reply, tool_reply
from fastapi.testclient import TestClient

from jarvis.api.http import create_app
from jarvis.app.call_preview import describe_call
from jarvis.config.models import JarvisConfig, MemoryConfig
from jarvis.config.secrets import SecretManager
from jarvis.core.event_bus import EventBus


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "preview.sqlite"


@pytest.fixture
def app(db_path):
    return create_app(
        config=JarvisConfig(memory=MemoryConfig(database_path=db_path)),
        secret_manager=SecretManager({"JARVIS_API_TOKEN": "test-token"}, use_keyring=False),
        event_bus=EventBus(),
        database_path=db_path,
    )


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        c.headers["Authorization"] = "Bearer test-token"
        project_id = c.post("/v1/projects", json={"name": "test-project"}).json()["id"]
        c.post("/v1/projects/current", json={"id": project_id})
        yield c


@pytest.fixture
def workspace(client, tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    project_id = client.get("/v1/projects/current").json()["id"]
    created = client.post("/v1/workspaces", json={"name": "ws", "path": str(root)})
    assert (
        client.post(f"/v1/projects/{project_id}/workspaces/{created.json()['id']}").status_code
        == 200
    )
    return root


def script(app, *replies) -> ScriptedModel:
    model = ScriptedModel(*replies)
    app.state.model_router.complete = model.complete
    return model


def wait_for(client, task_id, predicate, timeout=15.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        task = client.get(f"/v1/tasks/{task_id}").json()
        if predicate(task):
            return task
        if time.monotonic() > deadline:
            raise AssertionError(f"Timed out; the task is {task['status']}.")
        time.sleep(0.1)


def paused(task) -> bool:
    return task["status"] == "paused"


def finished(task) -> bool:
    return task["status"] in ("completed", "failed")


def write(name, content, call_id=None):
    return ("write_file", {"path": name, "content": content}, call_id or f"call_{name}")


def submit(client) -> str:
    return client.post("/v1/tasks", json={"user_request": "Edit"}).json()["id"]


def waiting_steps(task) -> list[dict]:
    return [s for s in task["steps"] if s["status"] == "waiting_for_approval"]


def approve(client, task_id, step_id) -> None:
    response = client.post(f"/v1/tasks/{task_id}/steps/{step_id}/approve", json={})
    assert response.status_code == 200, response.text


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def requested_previews(task) -> list[dict]:
    payloads = [
        json.loads(e["payload_json"] or "{}")
        for e in task["events"]
        if e["event_type"] == "approval_requested"
    ]
    return [p["preview"] for p in payloads if "preview" in p]


def test_asking_about_a_write_snapshots_the_file_it_would_overwrite(app, client, workspace):
    (workspace / "a.txt").write_bytes(b"one\ntwo\n")
    script(app, tool_reply(write("a.txt", "one\nTWO\n")), text_reply("done"))
    task_id = submit(client)

    task = wait_for(client, task_id, paused)

    [step] = waiting_steps(task)
    preview = step["preview"]
    assert preview["exists"] is True
    assert preview["sha256"] == sha(b"one\ntwo\n")
    assert "-two" in preview["diff"]
    assert "+TWO" in preview["diff"]
    assert requested_previews(task) == [preview]


def test_a_write_to_a_new_file_is_snapshotted_as_absent(app, client, workspace):
    script(app, tool_reply(write("new.txt", "hello\n")), text_reply("done"))
    task_id = submit(client)

    [step] = waiting_steps(wait_for(client, task_id, paused))

    assert step["preview"]["exists"] is False
    assert step["preview"]["sha256"] is None


def test_an_approved_write_runs_when_the_file_is_as_shown(app, client, workspace):
    (workspace / "a.txt").write_bytes(b"old\n")
    script(app, tool_reply(write("a.txt", "new\n")), text_reply("done"))
    task_id = submit(client)
    [step] = waiting_steps(wait_for(client, task_id, paused))

    approve(client, task_id, step["id"])
    task = wait_for(client, task_id, finished)

    assert task["status"] == "completed"
    assert (workspace / "a.txt").read_bytes() == b"new\n"


def test_a_write_is_refused_when_the_file_changed_after_the_user_was_asked(
    app, client, workspace
):
    (workspace / "a.txt").write_bytes(b"old\n")
    model = script(app, tool_reply(write("a.txt", "new\n")), text_reply("gave up"))
    task_id = submit(client)
    [step] = waiting_steps(wait_for(client, task_id, paused))

    (workspace / "a.txt").write_bytes(b"edited by someone else\n")
    approve(client, task_id, step["id"])
    task = wait_for(client, task_id, finished)

    assert (workspace / "a.txt").read_bytes() == b"edited by someone else\n"
    [failed] = [s for s in task["steps"] if s["id"] == step["id"]]
    assert failed["status"] == "failed"
    assert "changed" in failed["error"]
    # The model is told, so it can look again instead of assuming the write happened.
    # The loop's second request (a later one may be the reflection on the finished task).
    tool_messages = [m for m in model.requests[1].messages if m.role == "tool"]
    assert tool_messages[-1].content.startswith("Error:")


def test_a_write_to_a_new_file_is_refused_if_the_file_appeared_meanwhile(
    app, client, workspace
):
    script(app, tool_reply(write("new.txt", "mine\n")), text_reply("gave up"))
    task_id = submit(client)
    [step] = waiting_steps(wait_for(client, task_id, paused))

    (workspace / "new.txt").write_bytes(b"theirs\n")
    approve(client, task_id, step["id"])
    wait_for(client, task_id, finished)

    assert (workspace / "new.txt").read_bytes() == b"theirs\n"


def test_a_write_is_refused_if_the_file_was_deleted_meanwhile(app, client, workspace):
    (workspace / "a.txt").write_bytes(b"old\n")
    script(app, tool_reply(write("a.txt", "new\n")), text_reply("gave up"))
    task_id = submit(client)
    [step] = waiting_steps(wait_for(client, task_id, paused))

    (workspace / "a.txt").unlink()
    approve(client, task_id, step["id"])
    wait_for(client, task_id, finished)

    assert not (workspace / "a.txt").exists()


def test_the_second_of_two_batched_writes_to_one_file_is_refused(app, client, workspace):
    """Decision 6: both were shown against the same original, so the second no longer
    matches once the first has run."""
    (workspace / "a.txt").write_bytes(b"old\n")
    script(
        app,
        tool_reply(write("a.txt", "first\n", "call_1"), write("a.txt", "second\n", "call_2")),
        text_reply("done"),
    )
    task_id = submit(client)
    task = wait_for(client, task_id, lambda t: paused(t) and len(waiting_steps(t)) == 2)
    ids = [s["id"] for s in waiting_steps(task)]

    response = client.post(f"/v1/tasks/{task_id}/steps/batch", json={"approve": ids})
    assert response.status_code == 200, response.text
    task = wait_for(client, task_id, finished)

    statuses = [s["status"] for s in task["steps"]]
    assert statuses == ["completed", "failed"]
    assert (workspace / "a.txt").read_bytes() == b"first\n"


def test_an_approved_write_with_no_recorded_preview_is_not_run(
    app, client, workspace, db_path
):
    """A request without a snapshot (asked before previews were recorded) is not bound to
    anything the user saw, so the write does not run on it."""
    (workspace / "a.txt").write_bytes(b"old\n")
    script(app, tool_reply(write("a.txt", "new\n")), text_reply("gave up"))
    task_id = submit(client)
    [step] = waiting_steps(wait_for(client, task_id, paused))
    with sqlite3.connect(db_path) as db:
        for event_id, payload in db.execute(
            "SELECT id, payload_json FROM task_events WHERE event_type = 'approval_requested'"
        ).fetchall():
            data = json.loads(payload)
            data.pop("preview", None)
            db.execute(
                "UPDATE task_events SET payload_json = ? WHERE id = ?",
                (json.dumps(data), event_id),
            )

    approve(client, task_id, step["id"])
    task = wait_for(client, task_id, finished)

    assert (workspace / "a.txt").read_bytes() == b"old\n"
    [failed] = [s for s in task["steps"] if s["id"] == step["id"]]
    assert failed["status"] == "failed"


def test_the_preview_shown_for_a_write_is_the_snapshot_diff_not_the_whole_file():
    preview = {
        "exists": True,
        "sha256": "abc",
        "diff": ["--- a.txt", "+++ a.txt", "@@ -1,2 +1,2 @@", " one", "-two", "+TWO"],
    }
    lines = describe_call(
        "write_file", json.dumps({"path": "a.txt", "content": "one\nTWO\n"}), preview
    )

    assert ("del", "-two") in lines
    assert ("add", "+TWO") in lines
    assert ("plain", " one") in lines
    assert ("add", "+ one") not in lines


def test_the_preview_of_a_new_file_shows_every_line_it_creates():
    lines = describe_call(
        "write_file",
        json.dumps({"path": "n.txt", "content": "a\nb"}),
        {"exists": False, "sha256": None, "diff": None},
    )

    assert ("add", "+ a") in lines
    assert ("add", "+ b") in lines
    assert any("new file" in text for kind, text in lines if kind == "meta")


def test_control_characters_in_a_snapshot_diff_are_escaped():
    lines = describe_call(
        "write_file",
        json.dumps({"path": "a.txt", "content": "x"}),
        {"exists": True, "sha256": "abc", "diff": ["+\x1b[2Kx"]},
    )

    assert ("add", "+\\x1b[2Kx") in lines


# Review fixes (docs/phase18-review.md).

from jarvis.approvals.preview import snapshot  # noqa: E402
from jarvis.tools.filesystem import WriteFileTool  # noqa: E402


def _ws(root) -> list[dict]:
    return [{"path": str(root), "enabled": True}]


def test_a_change_of_line_endings_alone_is_shown_in_the_diff(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"a\r\nb\r\n")
    preview = snapshot(
        WriteFileTool(), json.dumps({"path": "a.txt", "content": "a\nb\n"}), _ws(tmp_path)
    )

    assert preview is not None and preview["diff"]
    lines = describe_call(
        "write_file", json.dumps({"path": "a.txt", "content": "a\nb\n"}), preview
    )
    assert ("del", "-a\\x0d") in lines
    assert ("add", "+a") in lines


def test_a_dropped_final_newline_is_shown_in_the_diff(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"a\nb\n")
    preview = snapshot(
        WriteFileTool(), json.dumps({"path": "a.txt", "content": "a\nb"}), _ws(tmp_path)
    )

    assert preview is not None
    assert "\\ No newline at end of file" in preview["diff"]


def test_a_file_that_cannot_be_read_gets_no_preview_instead_of_an_error(
    tmp_path, monkeypatch
):
    (tmp_path / "a.txt").write_bytes(b"old\n")

    def deny(self, *args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr("pathlib.Path.open", deny)
    monkeypatch.setattr("pathlib.Path.read_bytes", deny)

    assert (
        snapshot(WriteFileTool(), json.dumps({"path": "a.txt", "content": "x"}), _ws(tmp_path))
        is None
    )


def test_a_large_file_is_hashed_but_not_diffed(tmp_path, monkeypatch):
    monkeypatch.setattr("jarvis.approvals.preview.MAX_DIFF_BYTES", 10)
    data = b"0123456789abcdef\n"
    (tmp_path / "a.txt").write_bytes(data)

    preview = snapshot(
        WriteFileTool(), json.dumps({"path": "a.txt", "content": "x"}), _ws(tmp_path)
    )

    assert preview == {
        "path": str((tmp_path / "a.txt").resolve()),
        "exists": True,
        "sha256": sha(data),
        "diff": None,
    }


def test_an_unreadable_write_target_fails_only_that_call(app, client, workspace, monkeypatch):
    """The task goes on: the model is told the call did not run."""
    (workspace / "a.txt").write_bytes(b"old\n")
    monkeypatch.setattr("jarvis.tasks.queue.snapshot", lambda *a: None)
    script(app, tool_reply(write("a.txt", "new\n")), text_reply("could not"))
    task_id = submit(client)
    [step] = waiting_steps(wait_for(client, task_id, paused))

    approve(client, task_id, step["id"])
    task = wait_for(client, task_id, finished)

    assert task["status"] == "completed"
    assert (workspace / "a.txt").read_bytes() == b"old\n"


def test_the_approval_center_shows_each_request_tier_and_preview(app, client, workspace):
    """Bulk approval only takes Batch calls, so a client of the approval center must be able
    to see which ones those are, and what each would do."""
    (workspace / "a.txt").write_bytes(b"old\n")
    script(app, tool_reply(write("a.txt", "new\n")), text_reply("done"))
    task_id = submit(client)
    wait_for(client, task_id, paused)

    items = client.get("/v1/approvals/center").json()

    [item] = [i for i in items if i["task_id"] == task_id]
    assert item["metadata"]["tier"] == "batch"
    assert item["metadata"]["preview"]["sha256"] == sha(b"old\n")
