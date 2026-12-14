"""Phase 18, slice 6: `jarvis task approve <task> --all` (decision 8).

Every call the task is waiting on is printed in full (arguments, or the diff), then the user is
asked once. On yes, exactly the calls that were shown are approved together, through the batch
endpoint. Always-ask calls are never part of that: if one is waiting, nothing is approved and the
user is told to decide it on its own.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from jarvis.app.terminal import app

runner = CliRunner()

TASK_ID = "task-all-123456789012345678901234567890"


def _step(step_id: str, tier: str | None, path: str, content: str) -> dict:
    return {
        "id": step_id,
        "status": "waiting_for_approval",
        "tool_name": "write_file",
        "input_json": json.dumps({"path": path, "content": content}),
        "risk_level": "high",
        "tier": tier,
        "preview": {"exists": False, "sha256": None, "diff": None},
    }


def _serve(mock_client: MagicMock, steps: list[dict]) -> None:
    detail = {"id": TASK_ID, "status": "paused", "steps": steps}

    def get(url: str) -> MagicMock:
        response = MagicMock()
        response.json.return_value = [{"id": TASK_ID}] if url == "/v1/tasks" else detail
        return response

    mock_client.get.side_effect = get


def _client(mock_client_ctx: MagicMock, steps: list[dict]) -> MagicMock:
    mock_client = MagicMock()
    mock_client_ctx.return_value.__enter__.return_value = mock_client
    _serve(mock_client, steps)
    return mock_client


@patch("jarvis.app.terminal._get_api_client")
def test_all_shows_every_waiting_call_then_asks_once_and_approves_exactly_those(
    mock_client_ctx: MagicMock,
) -> None:
    client = _client(
        mock_client_ctx,
        [
            {"id": "done", "status": "completed", "tool_name": "read_file"},
            _step("s1", "batch", "a.txt", "alpha"),
            _step("s2", "batch", "b.txt", "beta"),
        ],
    )

    result = runner.invoke(app, ["task", "approve", TASK_ID, "--all"], input="y\n")

    assert result.exit_code == 0, result.stdout
    shown = result.stdout.split("Approve")[0]
    assert "a.txt" in shown and "alpha" in shown
    assert "b.txt" in shown and "beta" in shown
    assert result.stdout.count("[y/N]") == 1
    client.post.assert_called_once_with(
        f"/v1/tasks/{TASK_ID}/steps/batch", json={"approve": ["s1", "s2"], "deny": []}
    )


@patch("jarvis.app.terminal._get_api_client")
def test_all_approves_nothing_when_the_answer_is_no(mock_client_ctx: MagicMock) -> None:
    client = _client(
        mock_client_ctx,
        [_step("s1", "batch", "a.txt", "alpha"), _step("s2", "batch", "b.txt", "beta")],
    )

    result = runner.invoke(app, ["task", "approve", TASK_ID, "--all"], input="n\n")

    assert result.exit_code == 0
    assert "Nothing was approved" in result.stdout
    client.post.assert_not_called()


@patch("jarvis.app.terminal._get_api_client")
def test_all_never_approves_an_always_ask_call(mock_client_ctx: MagicMock) -> None:
    client = _client(mock_client_ctx, [_step("s1", "always_ask", "a.txt", "alpha")])

    result = runner.invoke(app, ["task", "approve", TASK_ID, "--all"], input="y\n")

    assert result.exit_code == 1
    assert "on its own" in result.stdout
    assert "[y/N]" not in result.stdout
    client.post.assert_not_called()


@patch("jarvis.app.terminal._get_api_client")
def test_all_treats_a_call_with_no_known_tier_as_always_ask(mock_client_ctx: MagicMock) -> None:
    client = _client(
        mock_client_ctx,
        [_step("s1", "batch", "a.txt", "alpha"), _step("s2", None, "b.txt", "beta")],
    )

    result = runner.invoke(app, ["task", "approve", TASK_ID, "--all"], input="y\n")

    assert result.exit_code == 1
    client.post.assert_not_called()


@patch("jarvis.app.terminal._get_api_client")
def test_all_fails_when_nothing_is_waiting(mock_client_ctx: MagicMock) -> None:
    client = _client(mock_client_ctx, [{"id": "s1", "status": "completed"}])

    result = runner.invoke(app, ["task", "approve", TASK_ID, "--all"])

    assert result.exit_code == 1
    assert "not waiting" in result.stdout
    client.post.assert_not_called()


@patch("jarvis.app.terminal._get_api_client")
def test_all_cannot_be_combined_with_step(mock_client_ctx: MagicMock) -> None:
    client = _client(mock_client_ctx, [_step("s1", "batch", "a.txt", "alpha")])

    result = runner.invoke(app, ["task", "approve", TASK_ID, "--all", "--step", "s1"])

    assert result.exit_code != 0
    client.post.assert_not_called()


@patch("jarvis.app.terminal._get_api_client")
def test_all_shows_markup_and_control_characters_literally(mock_client_ctx: MagicMock) -> None:
    _client(mock_client_ctx, [_step("s1", "batch", "a.txt", "[bold]x[/bold]\x1b[2K")])

    result = runner.invoke(app, ["task", "approve", TASK_ID, "--all"], input="n\n")

    assert "[bold]x[/bold]\\x1b[2K" in result.stdout
