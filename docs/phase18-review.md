# Phase 18 review (7829f08..c4ccb87)

`supermatt:code-review` checked the diff on three axes (standards, spec and adversarial), with one reviewer per axis, run once on 2026-12-15.

**Coverage.** Every reviewer was the same model family as the author. No second model family checked anything: `docs/agents/cross-model.json` does not exist, so the external peer was off. The cited lines were checked by hand instead of by a validator agent, so these checks are same-family only.

**Spec.** The spec is the Phase 18 section of `docs/gui-and-agent-loop-plan.md` plus `docs/phase18-handoff.md`.

**State at review time.**
- Windows suite: 987 passed, 40 skipped.
- ruff 226, mypy 103.
- The real daemon and CLI were driven with a scripted model (QA, below). That run passed.

**Verdict: Ready.** There is no P0 or P1. The three bugs below were fixed test-first in one commit, `0c8b94c`. After that commit the suite showed 993 passed, 40 skipped, with ruff and mypy still at 226 / 103. The other findings are open and yours to decide.

## Fixed in `0c8b94c`

| Sev | Finding | Test |
|---|---|---|
| P2 | **An unreadable write target failed the whole task.** `jarvis/approvals/preview.py` `old = path.read_bytes()` was outside any try. When a file could not be read (permissions, a lock), the `PermissionError` escaped from the snapshot taken while asking. The task then failed with "Unexpected error". Before slice 5, only that call failed. The reviewer reproduced it with an icacls read-deny.<br><br>Now: no snapshot is taken, the approved write is not run, and only that call fails. The file is hashed in 1 MB chunks and read whole only when a diff is wanted (1 MB or smaller). | `test_a_file_that_cannot_be_read_gets_no_preview_instead_of_an_error`, `test_an_unreadable_write_target_fails_only_that_call`, `test_a_large_file_is_hashed_but_not_diffed` |
| P2 | **A write that only changed line endings, or dropped the final newline, showed an empty diff.** The user saw "replaces the existing file; the changes:" with nothing under it. Two reviewers reproduced it. The diff now keeps line endings: a CR shows as `\x0d`, and a missing final newline is marked as in `git diff`. | `test_a_change_of_line_endings_alone_is_shown_in_the_diff`, `test_a_dropped_final_newline_is_shown_in_the_diff` |
| P2 | **The approval center gave no tier and no preview.** Since slice 4, `/v1/approvals/bulk` accepts only Batch requests, but a client of `/v1/approvals/center` could not tell which requests those were. Each action item's `metadata` now carries `tier` and `preview` (`ApprovalRepository.asked_as`). | `test_the_approval_center_shows_each_request_tier_and_preview` |

## Open: spec

1. **P3: `approve --all` refuses when the only waiting call is Always ask** (`jarvis/app/terminal.py`, `alone = [...]`). Approving one call is not batching, but the CLI sends the user to `--step`. A possible fix: when exactly one call is waiting, confirm it and use the single-step route.
2. **P3, not confirmed: a repeated ask could take a batch past 5.** `_ask_rest_of_batch` starts from `MAX_BATCH_SIZE - 1` and does not count steps that are already waiting. No normal path asks the first Batch call again while its batch waits.

## Open: adversarial

3. **P2: two writes to one file in one turn.** The second fails after it was approved (`jarvis/tools/filesystem.py`, "did not exist when the write was approved…"). Both calls are snapshotted before either runs, so the second preview describes the original file. This is what decision 6 says to do, and the model is told why. A friendlier option: end the batch at a later write to a path already in it, so that write is asked about after the earlier one runs. The trade-off is smaller batches.

## Open: standards

4. **P2: untested branches.** A reviewer mutated each of these lines and the suite still passed:
   - `jarvis/tasks/queue.py`: `or approval_req is not None` (a call already asked about stays on the approval path even if it would now be Auto);
   - `queue.py`: `if step["requires_approval"]:` (keeps a call that must be asked alone out of a batch);
   - `repositories.py` `is_batchable`: `return False` when a payload cannot be read.

   The size cap in the preview is now covered by `test_a_large_file_is_hashed_but_not_diffed`.
5. **P2: commit `af58ad3`** (mac-test-checklist, 2026-12-08) has a `Co-Authored-By: Claude Sonnet 5.5` trailer, which goes against the "commits only as the author" rule. Removing it means rewriting pushed history, which needs your go-ahead.
6. **P3 smells**, one tidy-up each:
   - the `project_id = ...` line appears twice in `queue.py`;
   - the `step_failed` insert is repeated in 4 places (`agent_loop.py` twice, `decisions.py`, `queue.py`);
   - `is_batchable` parses the payload itself instead of using `_first_requested_payload`;
   - `queue.py` reaches into `tool_executor._registry` in 3 places;
   - `_ask` takes `risk_level` and `tier` separately instead of an `Assessment`;
   - the tier is passed around as a plain string (`"batch"`) instead of `Tier`;
   - `type(tool) is WriteFileTool` is checked in two places to decide which tools get a preview.

## Open: from the handoff and QA

7. **Low, predates Phase 18.** `get_task_status` with another task's id returns that task's step outputs, even from another project, without asking.
8. **Friction, by decision 5.** A call with invalid arguments counts as unresolvable, so the user is asked about a call that will then fail validation.
9. **P3, predates Phase 18.** `jarvis/app/call_preview.py` keys its command layout on `"generic_command"`, but the tool is registered as `"command"`. Command calls therefore show the raw arguments instead of the command line.
10. **P3.** A new file whose content ends in `\n` shows a trailing empty `+ ` line in the preview.
11. **P3.** `jarvis task show` does not mention `approve --all` when several Batch calls are waiting.

## QA (real daemon and CLI, scripted model, scratch database)

- **Two batched writes:** both waited together. `task show` printed a real diff for the existing file and "creates a new file" for the new one. `approve --all` asked once and replied "Approved 2 call(s)". The task completed, and both files were correct.
- **An Always-ask `ls` command:** `approve --all` refused it ("must be decided on its own"), and nothing was approved.
- **A file edited by hand after the ask:** after approval the write was refused ("Refused: …"). The file kept the hand edit, and the model was told.
- The QA daemon was stopped afterwards.

## Graphify bot comments on PR #2 (2026-12-12, slice 4)

- **Bulk/batch route refuses to deny an Always-ask call** (`decisions.py` `decide_batch`): as
  designed (handoff: "refused if any is not a waiting Batch step"). Deny it alone with
  `task deny --step`. Left as is.
- **A write inside the workspace is Batch whatever its risk** (`tiers.py`): decision 3 (Batch =
  `write_file`/`patch_file` inside the workspace). Left as is.
- **`draft~1.md` counts as outside the workspace on Windows** (`scope.py` `_SHORT_NAME`): it is a
  valid 8.3 alias shape, so it cannot be told apart from one; it fails closed (an extra prompt).
  Left as is.
- **A step in both `approve` and `deny`**: `decide_batch` already refuses it with 422 ("A step is
  named more than once").
