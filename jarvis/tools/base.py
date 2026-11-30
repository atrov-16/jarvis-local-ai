"""Base definitions for Jarvis tools."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Any

from pydantic import BaseModel


class ToolCategory(str, Enum):
    """Categories for tool classification and policy enforcement."""
    READ_ONLY = "read_only"
    MUTATING = "mutating"
    DESTRUCTIVE = "destructive"
    SYSTEM = "system"
    EXTERNAL = "external"


@dataclass(frozen=True)
class ToolResult:
    """Standardized output from a tool execution."""
    success: bool
    data: Any = None
    error: str | None = None
    execution_time: float | None = None
    timeout_occurred: bool = False


class BaseTool(ABC):
    """Abstract base class for all Jarvis tools."""

    # The input fields that name filesystem paths, which decide whether a call is inside the
    # workspace (`jarvis/approvals/scope.py`). `()` means the tool takes none. None means
    # undeclared: its calls are treated as outside the workspace.
    path_arguments: tuple[str, ...] | None = None

    def __init__(
        self,
        name: str,
        description: str,
        category: ToolCategory,
        timeout_seconds: int = 60,
    ) -> None:
        self.name = name
        self.description = description
        self.category = category
        self.timeout_seconds = timeout_seconds

    def execution_timeout(self, inputs: dict[str, Any]) -> float:
        """Upper bound the executor enforces on `execute`, given the validated inputs.

        Tools that run subprocesses with their own (possibly caller-configured) timeout
        override this so the executor never cuts a command off before its own timeout
        fires and returns a structured result.
        """
        return self.timeout_seconds

    @abstractmethod
    def get_input_schema(self) -> type[BaseModel]:
        """Return the Pydantic model for this tool's input."""
        pass

    def llm_input_schema(self) -> dict[str, Any]:
        """JSON schema of the inputs as advertised to the model.

        Defaults to the input model's schema. A tool overrides this to advertise *less* than
        its input model accepts (for example enum values it does not implement yet), never
        more: the executor still validates every call against `get_input_schema()`.
        """
        return self.get_input_schema().model_json_schema()

    @abstractmethod
    async def execute(self, **kwargs: Any) -> ToolResult:
        """Perform the tool's core logic."""
        pass
