# Phase 18 handoff (approval tiers)

Branch `phase18/approval-tiers`, draft PR #2 to `main`. The settled decisions (do not reopen) and
the slice list are in the Phase 18 section of `docs/gui-and-agent-loop-plan.md`.

## Done and pushed

| Slice | Commit | What |
|---|---|---|
| 0 | `16f99bd` | `CLAUDE.md` status |
| 1 | `2e9ae51` | a call that never runs emits `step_failed` |
| decisions | `2b68db5` | decisions 1-8 written into the plan doc |
| 2 | `c94ae76` | `jarvis/approvals/scope.py`; tools declare `path_arguments` (undeclared = outside) |
| 3 | `285c92b` | `jarvis/approvals/tiers.py` (`TierPolicy`), `Tier`, `[approvals.tiers]`, `auto_approved` event, `tier` on `approval_requested` |
| extra | `7d98be3` | git tool hardening (not in the slice list, see below) |
| fix | `537ea4c` | null byte in a path refused (CI failed on Windows with Python 3.13 at `7d98be3`) |

Local state at `537ea4c`: Windows suite 952 passed, 40 skipped on both Python 3.12 and 3.13;
ruff 227 and mypy 105 (baseline file lowered to match). At `7d98be3` the macOS CI jobs passed on
both Pythons. Check CI on the branch head before starting.

**`7d98be3` was outside the slice list.** An adversarial pass over slices 2-3 showed that the
automatic `git` tool could run repository-supplied programs and print `.env` or files outside the
workspace. Those weaknesses predate Phase 18, but they broke the "never Auto" guarantee, so they
were fixed. `safe.bareRepository` needs git 2.38 or newer.

## Next: slice 4 (batching), then 5 and 6

Design worked out for slice 4, not yet written:

- Today the loop pauses on the first call that needs asking (`TaskQueue._execute_step`). When that
  call is Batch, also create requests for the turn's other pending Batch calls (the `pending`
  steps after it), at most 5 in all. Always-ask calls wait until the loop reaches them.
- No migration: read a request's tier from its `approval_requested` event payload
  (`correlation_id` = request id). Missing, or any value other than `batch`, means not batchable.
- `jarvis/tasks/decisions.py`: split `decide_step` into "apply one decision" and "queue the task".
  Queue it only when no step of the task is still `waiting_for_approval`.
- API: approve or deny with an explicit list of step ids, atomic, refused if any is not a waiting
  Batch step. No "whatever is pending now": that could approve calls the user never saw.
- `/v1/approvals/bulk` can approve several Always-ask requests at once today. That has to be
  refused.
- A config override of `batch` on a read-only tool is accepted (stricter than Auto), so a batch
  may hold it.

Slice 5: two `write_file` calls on one file in a batch will make the second refuse on the hash
check. That is the intended behaviour of decision 6.

## Open, to put in `docs/phase18-review.md`

- Low, predates Phase 18: `get_task_status` with another task's id returns that task's step
  outputs, even from another project, without asking.
- Friction, by decision 5: a call with invalid arguments counts as unresolvable, so the user is
  asked about a call that will then fail validation.

## Still to do after slice 6

- `supermatt:qa` on a scratch database (`JARVIS_DATABASE_PATH`) with a scripted model; stop any
  daemon it starts.
- `docs/mac-test-checklist.md`: add `test_a_symlink_is_judged_by_where_it_points`
  (`tests/test_approval_scope.py`, posix). `tests/test_git_hardening.py` runs on every platform.
- `supermatt:pr` body, `gh pr ready` (do not merge).
- One `supermatt:code-review` since `7829f08` into `docs/phase18-review.md`; fix only clear
  security or correctness bugs.

## Environment gotchas

- `gh` is not on the Git Bash PATH: use `C:\Program Files\GitHub CLI\gh.exe` from PowerShell.
- ECC's GateGuard hook blocks the first edit of each file until the asked facts are stated, and a
  search sent in the same batch does not count. A parallel batch can be left half applied: check
  before running tests.
- context-mode tools can be refused by the auto-mode check unless `cwd` is passed explicitly.
- Static baselines: `uv run python .github/scripts/static_baseline.py ruff` (and `mypy`).
- The full suite takes about 4.5 minutes; run it in the foreground with a 10 minute timeout.
- Local Python is 3.12; CI also runs 3.13. To run 3.13 without touching `.venv`, set
  `UV_PROJECT_ENVIRONMENT` to a scratch directory and use `uv run --python 3.13 pytest`.
- Test dummy tools must set `path_arguments = ()` or their calls will ask for approval.
- `docs/next-session-prompt.md` and `.claude/` are untracked on purpose.
