"""Phase 18, slice 4: the Batch calls of one turn are asked about together.

When the loop reaches a Batch call (`write_file`, `patch_file` inside the workspace), the turn's
other pending Batch calls are asked about at the same time, at most 5 in all. Always-ask calls
are never part of a batch: each waits until the loop reaches it. A batch is decided through
`POST /v1/tasks/{id}/steps/batch` with an explicit list of step ids, atomically. Each call is
still its own single-use approval, and the task goes back in the queue only when none of its
calls is still waiting.
"""

import asyncio
import json
import time

import pytest
from _agent_helpers import ScriptedModel, text_reply, tool_reply
from fastapi.testclient import TestClient

from jarvis.api.http import create_app
from jarvis.approvals.models import ApprovalActionType, ProposedAction, RiskLevel
from jarvis.config.models import JarvisConfig, MemoryConfig, TasksConfig
from jarvis.config.secrets import SecretManager
from jarvis.core.event_bus import EventBus


@pytest.fixture
def app(tmp_path):
    db_path = tmp_path / "batching.sqlite"
    return create_app(
        config=JarvisConfig(
            memory=MemoryConfig(database_path=db_path),
            # Above the batch limit, so that limit is the one a long turn meets.
            tasks=TasksConfig(max_tool_calls_per_turn=10),
        ),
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
    (root / "notes.txt").write_text("inside")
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


def write(name, content="x"):
    return ("write_file", {"path": name, "content": content}, f"call_{name}")


def submit(client) -> str:
    return client.post("/v1/tasks", json={"user_request": "Edit"}).json()["id"]


def asked(client, task_id) -> dict[str, str]:
    """tool_call_id -> tier, for every approval_requested event of the task."""
    events = client.get(f"/v1/tasks/{task_id}/events", params={"limit": 500}).json()
    return {
        payload["tool_call_id"]: payload["tier"]
        for e in events
        if e["event_type"] == "approval_requested"
        for payload in [json.loads(e["payload_json"])]
    }


def statuses(task) -> dict[str, str]:
    return {s["tool_call_id"]: s["status"] for s in task["steps"]}


def ids(task, *call_ids) -> list[str]:
    by_call = {s["tool_call_id"]: s["id"] for s in task["steps"]}
    return [by_call[c] for c in call_ids]


def test_the_batch_calls_of_a_turn_are_asked_about_together(client, app, workspace):
    script(app, tool_reply(write("a.txt"), write("b.txt"), write("c.txt")))
    task_id = submit(client)

    task = wait_for(client, task_id, paused)

    assert statuses(task) == {
        "call_a.txt": "waiting_for_approval",
        "call_b.txt": "waiting_for_approval",
        "call_c.txt": "waiting_for_approval",
    }
    assert asked(client, task_id) == {
        "call_a.txt": "batch",
        "call_b.txt": "batch",
        "call_c.txt": "batch",
    }
    pending = [a for a in client.get("/v1/approvals").json() if a["status"] == "pending"]
    assert len(pending) == 3


def test_an_always_ask_call_is_not_part_of_the_batch(client, app, workspace):
    delete = ("delete_file", {"path": "notes.txt"}, "call_delete")
    script(app, tool_reply(write("a.txt"), delete, write("b.txt")))
    task_id = submit(client)

    task = wait_for(client, task_id, paused)

    assert statuses(task) == {
        "call_a.txt": "waiting_for_approval",
        "call_delete": "pending",
        "call_b.txt": "waiting_for_approval",
    }
    assert asked(client, task_id) == {"call_a.txt": "batch", "call_b.txt": "batch"}


def test_an_always_ask_call_first_is_asked_alone(client, app, workspace):
    delete = ("delete_file", {"path": "notes.txt"}, "call_delete")
    script(app, tool_reply(delete, write("a.txt")))
    task_id = submit(client)

    task = wait_for(client, task_id, paused)

    assert statuses(task) == {"call_delete": "waiting_for_approval", "call_a.txt": "pending"}
    assert asked(client, task_id) == {"call_delete": "always_ask"}


def test_at_most_five_calls_are_asked_about_together(client, app, workspace):
    names = [f"{n}.txt" for n in "abcdefg"]
    script(app, tool_reply(*(write(n) for n in names)))
    task_id = submit(client)

    task = wait_for(client, task_id, paused)

    waiting = [c for c, s in statuses(task).items() if s == "waiting_for_approval"]
    assert waiting == [f"call_{n}" for n in names[:5]]


def test_the_task_waits_until_every_call_of_the_batch_is_decided(client, app, workspace):
    script(app, tool_reply(write("a.txt"), write("b.txt")), text_reply("Done."))
    task_id = submit(client)
    a, b = ids(wait_for(client, task_id, paused), "call_a.txt", "call_b.txt")

    assert client.post(f"/v1/tasks/{task_id}/steps/{a}/approve", json={}).status_code == 200
    time.sleep(1.5)  # longer than the worker's poll interval
    task = client.get(f"/v1/tasks/{task_id}").json()
    assert task["status"] == "paused"
    assert statuses(task) == {"call_a.txt": "approved", "call_b.txt": "waiting_for_approval"}
    assert not (workspace / "a.txt").exists()

    assert client.post(f"/v1/tasks/{task_id}/steps/{b}/deny", json={}).status_code == 200
    task = wait_for(client, task_id, lambda t: t["status"] == "completed")
    assert statuses(task) == {"call_a.txt": "completed", "call_b.txt": "skipped"}
    assert (workspace / "a.txt").read_text() == "x" and not (workspace / "b.txt").exists()


def decide_batch(client, task_id, approve=(), deny=(), reason=None):
    body = {"approve": list(approve), "deny": list(deny)}
    if reason is not None:
        body["reason"] = reason
    return client.post(f"/v1/tasks/{task_id}/steps/batch", json=body)


def test_a_batch_is_decided_in_one_call_some_approved_some_denied(client, app, workspace):
    model = script(
        app, tool_reply(write("a.txt"), write("b.txt"), write("c.txt")), text_reply("Done.")
    )
    task_id = submit(client)
    a, b, c = ids(wait_for(client, task_id, paused), "call_a.txt", "call_b.txt", "call_c.txt")

    resp = decide_batch(client, task_id, approve=[a, c], deny=[b], reason="not b")

    assert resp.status_code == 200
    assert {s["id"]: s["status"] for s in resp.json()["steps"]} == {
        a: "approved",
        b: "skipped",
        c: "approved",
    }
    task = wait_for(client, task_id, lambda t: t["status"] == "completed")
    assert statuses(task) == {
        "call_a.txt": "completed",
        "call_b.txt": "skipped",
        "call_c.txt": "completed",
    }
    assert sorted(p.name for p in workspace.iterdir()) == ["a.txt", "c.txt", "notes.txt"]
    # The second request is the turn after the batch (a third, for reflection, may follow).
    told = [m.content for m in model.requests[1].messages if m.role == "tool"]
    assert any("denied" in t and "not b" in t for t in told)


def test_an_always_ask_call_cannot_be_decided_as_a_batch(client, app, workspace):
    delete = ("delete_file", {"path": "notes.txt"}, "call_delete")
    script(app, tool_reply(delete))
    task_id = submit(client)
    [step_id] = ids(wait_for(client, task_id, paused), "call_delete")

    resp = decide_batch(client, task_id, approve=[step_id])

    assert resp.status_code == 409
    assert statuses(client.get(f"/v1/tasks/{task_id}").json()) == {
        "call_delete": "waiting_for_approval"
    }
    assert (workspace / "notes.txt").exists()


def test_a_batch_with_one_bad_step_decides_nothing(client, app, workspace):
    script(app, tool_reply(write("a.txt"), write("b.txt")))
    task_id = submit(client)
    a, b = ids(wait_for(client, task_id, paused), "call_a.txt", "call_b.txt")

    resp = decide_batch(client, task_id, approve=[a], deny=["not-a-step"])

    assert resp.status_code == 404
    task = client.get(f"/v1/tasks/{task_id}").json()
    assert statuses(task) == {
        "call_a.txt": "waiting_for_approval",
        "call_b.txt": "waiting_for_approval",
    }
    pending = [x for x in client.get("/v1/approvals").json() if x["status"] == "pending"]
    assert len(pending) == 2
    events = client.get(f"/v1/tasks/{task_id}/events", params={"limit": 500}).json()
    assert not any(e["event_type"] == "approval_granted" for e in events)


@pytest.mark.parametrize("body", [{"approve": [], "deny": []}, "same"])
def test_a_batch_must_name_each_step_once(client, app, workspace, body):
    script(app, tool_reply(write("a.txt"), write("b.txt")))
    task_id = submit(client)
    a, _ = ids(wait_for(client, task_id, paused), "call_a.txt", "call_b.txt")
    if body == "same":
        body = {"approve": [a], "deny": [a]}

    resp = client.post(f"/v1/tasks/{task_id}/steps/batch", json=body)

    assert resp.status_code == 422
    assert (
        statuses(client.get(f"/v1/tasks/{task_id}").json())["call_a.txt"] == "waiting_for_approval"
    )


def test_a_batch_cannot_name_another_tasks_step(client, app, workspace):
    script(app, tool_reply(write("a.txt")), tool_reply(write("b.txt")))
    first = submit(client)
    [a] = ids(wait_for(client, first, paused), "call_a.txt")
    second = submit(client)
    wait_for(client, second, paused)

    assert decide_batch(client, second, approve=[a]).status_code == 404
    assert statuses(client.get(f"/v1/tasks/{first}").json()) == {
        "call_a.txt": "waiting_for_approval"
    }


def bulk(client, action, *approval_ids):
    items = [{"id": i, "type": "action"} for i in approval_ids]
    return client.post("/v1/approvals/bulk", json={"action": action, "items": items})


def approval_of(client, step_id) -> str:
    return next(a["id"] for a in client.get("/v1/approvals").json() if a["step_id"] == step_id)


def test_bulk_cannot_approve_an_always_ask_call(client, app, workspace):
    delete = ("delete_file", {"path": "notes.txt"}, "call_delete")
    script(app, tool_reply(delete))
    task_id = submit(client)
    [step_id] = ids(wait_for(client, task_id, paused), "call_delete")

    resp = bulk(client, "approve", approval_of(client, step_id))

    assert resp.json()["summary"] == {"total": 1, "success": 0, "failed": 1}
    assert "on its own" in resp.json()["results"][0]["error"]
    time.sleep(1.5)
    assert statuses(client.get(f"/v1/tasks/{task_id}").json()) == {
        "call_delete": "waiting_for_approval"
    }
    assert (workspace / "notes.txt").exists()


def test_bulk_can_still_deny_an_always_ask_call(client, app, workspace):
    delete = ("delete_file", {"path": "notes.txt"}, "call_delete")
    script(app, tool_reply(delete), text_reply("OK."))
    task_id = submit(client)
    [step_id] = ids(wait_for(client, task_id, paused), "call_delete")

    assert bulk(client, "deny", approval_of(client, step_id)).json()["summary"]["success"] == 1
    task = wait_for(client, task_id, lambda t: t["status"] == "completed")
    assert statuses(task) == {"call_delete": "skipped"}


def test_bulk_approves_batch_calls(client, app, workspace):
    script(app, tool_reply(write("a.txt"), write("b.txt")), text_reply("Done."))
    task_id = submit(client)
    a, b = ids(wait_for(client, task_id, paused), "call_a.txt", "call_b.txt")

    resp = bulk(client, "approve", approval_of(client, a), approval_of(client, b))

    assert resp.json()["summary"]["success"] == 2
    task = wait_for(client, task_id, lambda t: t["status"] == "completed")
    assert statuses(task) == {"call_a.txt": "completed", "call_b.txt": "completed"}


def test_a_call_to_an_unknown_tool_is_left_for_the_loop(client, app, workspace):
    script(app, tool_reply(write("a.txt"), ("no_such_tool", {}, "call_unknown")))
    task_id = submit(client)

    task = wait_for(client, task_id, paused)

    assert statuses(task) == {"call_a.txt": "waiting_for_approval", "call_unknown": "pending"}


def test_bulk_cannot_approve_a_request_with_no_tier(client, app):
    async def create() -> str:
        action = ProposedAction(
            action_type=ApprovalActionType.TOOL,
            summary="Standalone request",
            action_json="{}",
            risk_level=RiskLevel.MEDIUM,
        )
        return await app.state.approval_broker.create_request(action)

    approval_id = asyncio.run(create())

    assert bulk(client, "approve", approval_id).json()["summary"]["success"] == 0
    assert client.get(f"/v1/approvals/{approval_id}").json()["status"] == "pending"


def test_each_waiting_step_reports_the_tier_it_was_asked_in(app, client, workspace):
    """Clients (e.g. `jarvis task approve --all`) need to know which calls may be batched."""
    script(
        app,
        tool_reply(
            ("command", {"binary": "ls", "args": []}, "call_cmd"),
        ),
        text_reply("done"),
    )
    task_id = submit(client)
    task = wait_for(client, task_id, paused)
    [cmd] = [s for s in task["steps"] if s["status"] == "waiting_for_approval"]
    assert cmd["tier"] == "always_ask"

    client.post(f"/v1/tasks/{task_id}/cancel")
    script(app, tool_reply(write("a.txt"), write("b.txt")), text_reply("done"))
    task_id = submit(client)
    task = wait_for(
        client,
        task_id,
        lambda t: paused(t)
        and len([s for s in t["steps"] if s["status"] == "waiting_for_approval"]) == 2,
    )
    assert [s["tier"] for s in task["steps"]] == ["batch", "batch"]
