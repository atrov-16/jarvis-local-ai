# macOS test checklist

Tests marked `macos` or `posix` that have been added on the Windows laptop and have **not yet
run on a Mac**. They are skipped on Windows, so a green Windows run says nothing about them.

On the Mac: `git pull`, then `uv sync --group dev` and `uv run pytest -ra`. When the run is
green, clear the list below and note the commit it was green at.

Last green macOS run: by hand on 2026-12-08 at `c5559f6` (`phase18/approval-tiers`), macOS arm64,
Python 3.12 and 3.13: 930 passed, 62 skipped on each. ruff (227) and mypy (105) matched the
baseline.

## Not yet run on a Mac

Nothing. This run covered `test_a_symlink_is_judged_by_where_it_points`
(`tests/test_approval_scope.py`, posix), which `docs/phase18-handoff.md` asked to have listed here.
Checked again at `0c8b94c` (2026-12-15): no `macos` or `posix` test was added since `c5559f6`;
`tests/test_git_hardening.py` runs on every platform. CI is the macOS signal until the next Mac run.
