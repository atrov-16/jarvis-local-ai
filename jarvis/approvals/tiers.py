"""Which approval tier a tool call falls in: Auto, Batch or Always ask.

The tier is derived here from the tool's category, the call's risk and its paths. Whatever is
not recognised is asked about. Tiers only decide how a call is approved: the tools still
enforce the path policy themselves when they run.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from jarvis.approvals.broker import ApprovalBroker
from jarvis.approvals.models import ProposedAction, RiskLevel, Tier
from jarvis.approvals.scope import is_outside_workspace
from jarvis.tools.base import BaseTool, ToolCategory
from jarvis.tools.filesystem import PatchFileTool, WriteFileTool
from jarvis.tools.git import GitOperation, GitTool, GitToolInput

# The only edits that can be batched. Matched by exact type, not by name or subclass.
PLAIN_EDITS: tuple[type[BaseTool], ...] = (WriteFileTool, PatchFileTool)
# Git operations that only read. Listed here, so an operation the tool gains later is asked
# about until it is added on purpose.
READ_ONLY_GIT = frozenset({GitOperation.STATUS, GitOperation.DIFF, GitOperation.LOG})
_STRICTNESS = {Tier.AUTO: 0, Tier.BATCH: 1, Tier.ALWAYS_ASK: 2}

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Assessment:
    tier: Tier
    risk_level: RiskLevel


class TierPolicy:
    def __init__(
        self, broker: ApprovalBroker, overrides: Mapping[str, Tier] | None = None
    ) -> None:
        self._broker = broker
        self._overrides = dict(overrides or {})

    async def assess(
        self, action: ProposedAction, tool: BaseTool, workspaces: list[dict[str, Any]]
    ) -> Assessment:
        """The tier and risk of `action`, a call to `tool` in a project with `workspaces`."""
        outside = is_outside_workspace(tool, action.action_json, workspaces)
        category = _call_category(tool, action.action_json)
        risk = await self._broker.get_risk_level(action, category, outside)
        derived = _derive(tool, category, risk, outside)
        return Assessment(self._override(tool.name, derived), risk)

    def _override(self, tool_name: str, derived: Tier) -> Tier:
        """Apply the configured tier for this tool, if it is at least as strict."""
        wanted = self._overrides.get(tool_name)
        if wanted is None:
            return derived
        if _STRICTNESS[wanted] < _STRICTNESS[derived]:
            LOG.warning(
                "Ignoring the approvals.tiers override %s = %s: it is looser than %s.",
                tool_name,
                wanted.value,
                derived.value,
            )
            return derived
        return wanted


def _call_category(tool: BaseTool, input_json: str) -> ToolCategory:
    """What this particular call does. The git tool is read-only, but its input also names
    write operations."""
    if isinstance(tool, GitTool):
        try:
            operation = GitToolInput.model_validate(json.loads(input_json)).operation
        except ValueError:
            return ToolCategory.MUTATING
        if operation not in READ_ONLY_GIT:
            return ToolCategory.MUTATING
    return tool.category


def _derive(tool: BaseTool, category: ToolCategory, risk: RiskLevel, outside: bool) -> Tier:
    if outside:
        return Tier.ALWAYS_ASK
    if category is ToolCategory.READ_ONLY and risk is RiskLevel.LOW:
        return Tier.AUTO
    if type(tool) in PLAIN_EDITS:
        return Tier.BATCH
    return Tier.ALWAYS_ASK
