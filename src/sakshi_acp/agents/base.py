"""What the library must know about one agent."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..rpc import RpcError
from ..types import FaultKind, Given, Unsettable


class AgentProfile(ABC):
    """One agent's command, option names, permission mode, given context and error shapes."""

    name: str
    command: tuple[str, ...]
    model_option: str
    effort_option: str

    @abstractmethod
    def mode(self, given: Given) -> str:
        """The least-asking mode that still leaves the session's tool lists enforceable."""

    @abstractmethod
    def session_params(self, given: Given) -> dict:
        """The ``session/new`` fields that carry ``given``; raises ``Unsettable`` for a value
        this agent cannot set per session."""

    @abstractmethod
    def fault_kind(self, error: RpcError) -> FaultKind:
        """The kind of a failed turn, from the agent's raw error."""

    def resets_at(self, error: RpcError) -> str | None:
        """When a ``quota`` fault's limit resets, where the agent's error says."""
        return None

    def refuse(self, value: str, where: str) -> Unsettable:
        return Unsettable(self.name, value, where)


def text_content(text: str) -> list[dict]:
    return [{"type": "text", "text": text}]
