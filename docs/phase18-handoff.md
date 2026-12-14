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
| 4 | `0e949de` | a turn's Batch calls are asked together (at most 5); `POST /v1/tasks/{id}/steps/batch`; bulk refuses Always ask |
| 5 | `f46477c` | `jarvis/approvals/preview.py`: the preview is snapshotted when asking; an approved `write_file` is refused if the file changed |
| 6 | `c4ccb87` | `jarvis task approve --all`: shows every waiting call, asks once |
| review | `0c8b94c` | review fixes: unreadable file, visible line-ending changes, tier and preview in the approval center |

Local state at `537ea4c`: Windows suite 952 passed, 40 skipped on both Python 3.12 and 3.13;
ruff 227 and mypy## Status: all slices done

QA (real daemon and CLI, scripted model) and the code review are done: see
`docs/phase18-review.md`, which also lists every open item. At `0c8b94c`: Windows suite 993 passed,
40 skipped; ruff 226, mypy 103. What is left: CI green on Windows and macOS at the branch head,
then the merge into `main` (only when the author says so).

 after slice 6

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
