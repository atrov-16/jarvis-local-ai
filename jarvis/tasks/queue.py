"""Task queue and background worker for single-threaded task execution.

The worker picks queued tasks one at a time and hands each to the `AgentLoop`
(`jarvis/tasks/agent_loop.py`), which drives the model/tool conversation. This module owns
what the loop shares with the rest of the daemon: the worker, executing one tool-call step
(risk classification, approval, one-time consumption), and the failure/interruption helpers.

Task lifecycle invariants enforced here:
- Every status change is a compare-and-set (`TaskRepository.transition`) from the states
  it is valid from, so a concurrent user action (cancel, deny) is never overwritten.
- A task becomes `completed` only through the loop, when the model gives its final answer.
- Shutdown never fabricates completion: an in-progress task becomes `interrupted`.
- Any unexpected error while running fails the task (and its running step) instead of leaving
  it stuck in `running`.
- A tool call that fails does not fail the task: the model is told and decides what to do.
- A step approval authorises exactly one execution attempt (see `ApprovalRepository.is_consumed`).
- A task waiting for approval is `paused` and holds no worker slot.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from typing import Any

from jarvis.approvals.broker import ApprovalBroker
from jarvis.approvals.models import ApprovalActionType, ProposedAction, RiskLevel, Tier
from jarvis.approvals.preview import snapshot
from jarvis.approvals.tiers import TierPolicy
from jarvis.core.event_bus import EventBus
from jarvis.memory.store import MemoryStore
from jarvis.models.router import ModelRouter
from jarvis.storage.unit_of_work import UnitOfWork, UnitOfWorkScope
from jarvis.tasks.agent_loop import (
    DEFAULT_MAX_TOOL_CALLS_PER_TURN,
    DEFAULT_MAX_TURNS,
    AgentLoop,
    StepOutcome,
)
from jarvis.tools.base import BaseTool
from jarvis.tools.executor import ToolExecutor
from jarvis.tools.filesystem import WriteFileTool

LOG = logging.getLogger(__name__)

# States in which the worker may still be acting on a task.
ACTIVE_STATUSES = ("queued", "planning", "running")
# At most this many Batch calls of one turn are asked about together (decision 2).
MAX_BATCH_SIZE = 5


def _call_identity(step: dict[str, Any]) -> dict[str, object]:
    """Which model tool call a step event is about (clients match events to calls by this)."""
    return {"tool_call_id": step.get("tool_call_id"), "tool_name": step.get("tool_name")}


class TaskQueue:
    def __init__(
        self,
        uow: UnitOfWork,
        event_bus: EventBus,
        model_router: ModelRouter,
        tool_executor: ToolExecutor,
        approval_broker: ApprovalBroker,
        *,
        max_turns: int = DEFAULT_MAX_TURNS,
        max_tool_calls_per_turn: int = DEFAULT_MAX_TOOL_CALLS_PER_TURN,
        tier_overrides: Mapping[str, Tier] | None = None,
    ) -> None:
        self._uow = uow
        self._event_bus = event_bus
        self._tool_executor = tool_executor
        self._approval_broker = approval_broker
        self._tier_policy = TierPolicy(approval_broker, tier_overrides)
        known = {tool.name for tool in tool_executor._registry.list_tools()}
        for name in sorted(set(tier_overrides or {}) - known):
            # A typo would otherwise look like a stricter setting that is silently missing.
            LOG.warning("approvals.tiers names an unknown tool %r; it has no effect.", name)
        self._worker_task: asyncio.Task[None] | None = None
        self._event_listener_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._agent_loop = AgentLoop(
            uow=uow,
            event_bus=event_bus,
            model_router=model_router,
            tool_registry=tool_executor._registry,
            memory_store_factory=lambda: MemoryStore(uow),
            execute_step=self._execute_step,
            fail_task=self._fail_task,
            interrupt_task=self._interrupt_task,
            should_stop=self._stop_event.is_set,
            max_turns=max_turns,
            max_tool_calls_per_turn=max_tool_calls_per_turn,
        )

    async def start(self) -> None:
        """Start the background worker."""
        if self._worker_task is None:
            self._worker_task = asyncio.create_task(self._worker_loop())
            LOG.info("TaskQueue worker started.")
        if self._event_listener_task is None:
            self._event_listener_task = asyncio.create_task(self._event_listener_loop())

    async def stop(self) -> None:
        """Stop the background worker.

        The worker gets a grace period to reach a step boundary (where it marks the task
        `interrupted`). If a step is still executing after that, the worker is cancelled;
        cancellation terminates any child process and also marks the task `interrupted`.
        """
        self._stop_event.set()
        if self._worker_task:
            try:
                await asyncio.wait_for(asyncio.shield(self._worker_task), timeout=5.0)
            except TimeoutError:
                self._worker_task.cancel()
                try:
                    await asyncio.wait_for(self._worker_task, timeout=5.0)
                except (asyncio.CancelledError, TimeoutError):
                    pass
                except Exception as e:
                    LOG.exception(f"TaskQueue worker failed during shutdown: {e}")
            self._worker_task = None

        if self._event_listener_task:
            self._event_listener_task.cancel()
            self._event_listener_task = None

        LOG.info("TaskQueue worker stopped.")

    async def _event_listener_loop(self) -> None:
        subscription = self._event_bus.subscribe(max_queue_size=1000, name="task-queue")
        try:
            while not self._stop_event.is_set():
                try:
                    event = await subscription.get()
                    if event.type == "memory.retrieved":
                        memory_ids = event.payload.get("memory_ids", [])
                        if memory_ids:
                            try:
                                async with self._uow.begin() as unit:
                                    assert unit.repositories is not None
                                    await unit.repositories.memory.update_memory_access(memory_ids)
                            except Exception as e:
                                LOG.exception(f"Failed to update memory access: {e}")
                except Exception as e:
                    LOG.exception(f"Unexpected error in event listener loop: {e}")
        except asyncio.CancelledError:
            pass
        finally:
            await subscription.close()

    async def _worker_loop(self) -> None:
        """The main loop for processing tasks sequentially."""
        while not self._stop_event.is_set():
            try:
                task_to_run = await self._get_next_task()
                if task_to_run:
                    await self._process_task(task_to_run)
                else:
                    await asyncio.sleep(1.0)
            except Exception as e:
                LOG.exception(f"Error in TaskQueue worker loop: {e}")
                await asyncio.sleep(5.0)

    async def _get_next_task(self) -> dict[str, Any] | None:
        """Fetch the next queued task: new, approved/denied-and-resumed, or explicitly resumed."""
        async with self._uow.begin() as unit:
            assert unit.connection is not None
            cursor = await unit.connection.execute(
                """
                SELECT * FROM tasks
                WHERE status = 'queued'
                ORDER BY priority ASC, created_at ASC
                LIMIT 1
                """
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def _process_task(self, task: dict[str, Any]) -> None:
        task_id = task["id"]
        try:
            await self._agent_loop.run(task_id)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Unexpected error (including failures persisting results): never leave the
            # task stuck in running and never report success.
            LOG.exception(f"Unexpected error processing task {task_id}: {e}")
            await self._fail_task(task_id, f"Unexpected error: {e}")

    async def _execute_step(self, task_id: str, step: dict[str, Any]) -> StepOutcome:
        step_id = step["id"]
        LOG.info(f"Executing step {step_id}: {step['title']}")

        # 1. Resolve Tool Category and Workspace Policies
        tool_name = step["tool_name"]
        async with self._uow.begin() as unit:
            assert unit.repositories is not None
            # Refresh step data to get the latest status (important for resumption)
            current_step = await unit.repositories.tasks.get_step(step_id)
            if not current_step or current_step["task_id"] != task_id:
                raise RuntimeError(f"Step {step_id} no longer exists for task {task_id}.")

            task = await unit.repositories.tasks.get(task_id)
            assert task is not None
            project_id = str(task["project_id"]) if task["project_id"] else None

            # Get tool info
            try:
                tool = self._tool_executor._registry.get(tool_name)
            except KeyError:
                error = f"Tool not found: {tool_name}"
                await self._record_step_failure(unit, task_id, current_step, error)
                return StepOutcome.FAILED

            # Unified Risk Classification
            proposed_action = self._proposed_action(task_id, current_step, project_id)

            # The same workspaces judge the call here and confine the tool when it runs.
            workspaces = (
                await unit.repositories.projects.list_workspaces(project_id) if project_id else []
            )
            assessment = await self._tier_policy.assess(proposed_action, tool, workspaces)
            risk_level = assessment.risk_level

            approvals = unit.repositories.approvals
            approval_req = await approvals.get_latest_for_step(task_id, step_id, "tool")
            # A step that was ever asked about stays on the approval path, even if it would
            # now be automatic: what the user approved is what gets verified and consumed.
            needs_approval = (
                assessment.tier is not Tier.AUTO
                or bool(current_step["requires_approval"])
                or approval_req is not None
            )

            approval_request_id = None
            expected_base: dict[str, Any] | None = None
            if needs_approval:
                consumed = bool(
                    approval_req
                    and approval_req["status"] == "approved"
                    and await approvals.is_consumed(approval_req["id"])
                )

                if not approval_req or approval_req["status"] != "approved" or consumed:
                    asked_tier = (
                        # An automatic call that still has to be asked is asked alone.
                        Tier.ALWAYS_ASK if assessment.tier is Tier.AUTO else assessment.tier
                    )
                    await self._ask(
                        unit,
                        task_id,
                        current_step,
                        proposed_action,
                        risk_level,
                        asked_tier,
                        approval_req,
                        preview_of=(tool, workspaces),
                        consumed=consumed,
                    )
                    if asked_tier is Tier.BATCH:
                        await self._ask_rest_of_batch(unit, task_id, workspaces)
                    # Halt task execution
                    if await unit.repositories.tasks.transition(
                        task_id, "paused", from_statuses=("running",)
                    ):
                        await unit.repositories.tasks.insert_event(
                            task_id=task_id,
                            step_id=step_id,
                            event_type="status_change",
                            message="Task paused awaiting step approval",
                            payload={"status": "paused"},
                        )
                    return StepOutcome.PAUSED

                approval_request_id = approval_req["id"]
                if type(tool) is WriteFileTool:
                    # The write runs only on the file the user was shown (decision 6).
                    expected_base = await approvals.preview_for(approval_request_id)
                    if expected_base is None:
                        await self._record_step_failure(
                            unit,
                            task_id,
                            current_step,
                            "Not run: this write was approved without a recorded preview of "
                            "the file, so it is not bound to what the user saw.",
                            correlation_id=approval_request_id,
                        )
                        return StepOutcome.FAILED

            # 2. Mark step as running, but only if the task is still running: a cancel that
            # landed after the loop's last check must stop the call here. The no-op
            # compare-and-set takes the write lock, so the check and the start are atomic.
            if not await unit.repositories.tasks.transition(
                task_id, "running", from_statuses=("running",)
            ):
                LOG.info(f"Task {task_id} stopped running; not starting step {step_id}.")
                return StepOutcome.STOPPED
            if not needs_approval:
                # Nobody is asked about this call, so the log records why.
                await unit.repositories.tasks.insert_event(
                    task_id=task_id,
                    step_id=step_id,
                    event_type="auto_approved",
                    message=f"Ran without asking: {step['title']}",
                    payload={
                        "tier": assessment.tier.value,
                        "risk_level": risk_level.value,
                        **_call_identity(current_step),
                    },
                )
            # The step_started event carries the approval id; it is written in this same
            # transaction and marks the approval as consumed.
            await unit.repositories.tasks.update_step(
                step_id,
                status="running",
                attempt_count=current_step["attempt_count"] + 1
            )
            await unit.repositories.tasks.insert_event(
                task_id=task_id,
                step_id=step_id,
                event_type="step_started",
                message=f"Starting step: {step['title']}",
                payload=_call_identity(current_step),
                correlation_id=approval_request_id
            )

        # 3. Context Preparation
        context: dict[str, Any] = {
            "uow": self._uow,
            "project_id": project_id,
            "task_id": task_id,
            "current_task_id": task_id,
            "workspaces": workspaces,
        }
        if expected_base is not None:
            context["expected_base"] = expected_base

        # 4. Actual Execution
        result = await self._tool_executor.execute_step(
            tool_name=tool_name,
            input_json=step["input_json"],
            approval_request_id=approval_request_id,
            **context
        )

        # 5. Result Handling
        async with self._uow.begin() as unit:
            assert unit.repositories is not None
            if result.success:
                await unit.repositories.tasks.update_step(
                    step_id,
                    status="completed",
                    output_json=json.dumps(result.data)
                )
                await unit.repositories.tasks.insert_event(
                    task_id=task_id,
                    step_id=step_id,
                    event_type="step_completed",
                    message=f"Completed step: {step['title']}",
                    payload={
                        "execution_time": result.execution_time,
                        "success": True,
                        **_call_identity(current_step),
                    },
                    correlation_id=approval_request_id
                )
                return StepOutcome.COMPLETED

            await self._record_step_failure(
                unit,
                task_id,
                current_step,
                result.error or "Tool reported failure without an error message.",
                correlation_id=approval_request_id,
                timeout=result.timeout_occurred,
            )
            return StepOutcome.FAILED

    async def _ask(
        self,
        unit: UnitOfWorkScope,
        task_id: str,
        step: dict[str, Any],
        proposed_action: ProposedAction,
        risk_level: RiskLevel,
        tier: Tier,
        approval_req: dict[str, Any] | None,
        *,
        preview_of: tuple[BaseTool, list[dict[str, Any]]],
        consumed: bool = False,
    ) -> None:
        """Put `step` in front of the user: a fresh request unless one is still pending.

        A fresh request snapshots the call's preview (`preview_of` is the tool and the
        workspaces); asking again about a pending request repeats its snapshot."""
        assert unit.repositories is not None
        correlation_id = approval_req["id"] if approval_req else None
        if not approval_req or approval_req["status"] != "pending":
            # None yet, or the last one was denied/expired/cancelled or already used for a
            # previous attempt: this attempt needs fresh consent.
            proposed_action.risk_level = risk_level
            correlation_id = await self._approval_broker.create_request(proposed_action, unit=unit)
            tool, workspaces = preview_of
            preview = snapshot(tool, step["input_json"], workspaces)
        else:
            preview = await unit.repositories.approvals.preview_for(str(correlation_id))

        message = f"Step '{step['title']}' requires approval (Risk: {risk_level.value})."
        if consumed:
            message += " The previous approval was already used by an earlier attempt."
        await unit.repositories.tasks.update_step(step["id"], status="waiting_for_approval")
        await unit.repositories.tasks.insert_event(
            task_id=task_id,
            step_id=step["id"],
            event_type="approval_requested",
            message=message,
            payload={
                "status": "waiting_for_approval",
                "risk_level": risk_level.value,
                # Read back when the user decides a batch: only `batch` can be batched.
                "tier": tier.value,
                "approval_id": correlation_id,
                "tool_call_id": step["tool_call_id"],
                "tool_name": step["tool_name"],
                **({"preview": preview} if preview is not None else {}),
            },
            severity="warning",
            correlation_id=correlation_id,
        )

    async def _ask_rest_of_batch(
        self,
        unit: UnitOfWorkScope,
        task_id: str,
        workspaces: list[dict[str, Any]],
    ) -> None:
        """Ask about the other pending Batch calls of the turn, with the one just asked about.

        Every step of an earlier turn has finished before the model is asked again, and a step
        stays pending until it is asked about or run, so the pending steps are the rest of the
        turn. Always-ask calls are left alone:
        each is asked on its own when the loop reaches it.
        """
        assert unit.repositories is not None
        tasks = unit.repositories.tasks
        task = await tasks.get(task_id)
        assert task is not None
        project_id = str(task["project_id"]) if task["project_id"] else None
        room = MAX_BATCH_SIZE - 1
        for row in await tasks.list_steps(task_id):
            step: dict[str, Any] = dict(row)
            if room <= 0:
                break
            if step["status"] != "pending":
                continue
            try:
                tool = self._tool_executor._registry.get(step["tool_name"])
            except KeyError:
                continue  # Fails when the loop reaches it.
            if step["requires_approval"]:
                continue  # Asked alone (see `_execute_step`).
            action = self._proposed_action(task_id, step, project_id)
            assessment = await self._tier_policy.assess(action, tool, workspaces)
            if assessment.tier is not Tier.BATCH:
                continue
            await self._ask(
                unit,
                task_id,
                step,
                action,
                assessment.risk_level,
                Tier.BATCH,
                None,
                preview_of=(tool, workspaces),
            )
            room -= 1

    @staticmethod
    def _proposed_action(
        task_id: str, step: dict[str, Any], project_id: str | None
    ) -> ProposedAction:
        return ProposedAction(
            action_type=ApprovalActionType.TOOL,
            summary=f"Execute tool: {step['tool_name']} ({step['title']})",
            action_json=step["input_json"] or "{}",
            task_id=task_id,
            step_id=step["id"],
            context_id=project_id,
        )

    async def _record_step_failure(
        self,
        unit: UnitOfWorkScope,
        task_id: str,
        step: dict[str, Any],
        error: str,
        *,
        correlation_id: str | None = None,
        timeout: bool = False,
    ) -> None:
        """Expected, unsuccessful tool call: fail the step. The task is not failed: the agent
        loop reports the error to the model, which decides what to do next."""
        assert unit.repositories is not None
        tasks = unit.repositories.tasks
        step_id = step["id"]
        await tasks.update_step(step_id, status="failed", error=error)
        await tasks.insert_event(
            task_id=task_id,
            step_id=step_id,
            event_type="step_failed",
            message=f"Step failed: {error}",
            payload={"error": error, "timeout": timeout, **_call_identity(step)},
            severity="error",
            correlation_id=correlation_id,
        )

    async def _fail_task(self, task_id: str, reason: str) -> None:
        """Fail any running step and the task, if it is still active."""
        try:
            async with self._uow.begin() as unit:
                assert unit.repositories is not None
                tasks = unit.repositories.tasks
                failed_steps = await tasks.fail_running_steps(task_id, error=reason)
                if await tasks.transition(task_id, "failed", from_statuses=ACTIVE_STATUSES):
                    await tasks.insert_event(
                        task_id=task_id,
                        event_type="status_change",
                        message=f"Task failed: {reason}",
                        payload={"status": "failed", "error": reason, "failed_steps": failed_steps},
                        severity="error",
                    )
        except Exception as e:
            # Startup recovery will mark the task interrupted if this cannot be persisted.
            LOG.exception(f"Could not persist failure for task {task_id}: {e}")

    async def _interrupt_task(self, task_id: str, reason: str) -> None:
        """Daemon shutdown: record the task as interrupted (resumable), never completed."""
        try:
            async with self._uow.begin() as unit:
                assert unit.repositories is not None
                tasks = unit.repositories.tasks
                interrupted_steps = await tasks.fail_running_steps(
                    task_id,
                    error=f"Interrupted: {reason}. The action may have partially completed.",
                )
                if await tasks.transition(task_id, "interrupted", from_statuses=("running",)):
                    await tasks.insert_event(
                        task_id=task_id,
                        event_type="status_change",
                        message=f"Task interrupted: {reason}",
                        payload={
                            "status": "interrupted",
                            "reason": reason,
                            "interrupted_steps": interrupted_steps,
                        },
                        severity="warning",
                    )
        except Exception as e:
            LOG.exception(f"Could not persist interruption for task {task_id}: {e}")
