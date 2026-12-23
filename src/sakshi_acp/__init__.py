"""One Python client for Claude Code, Codex and Hermes Agent over the Agent Client Protocol."""

from .agents import AGENTS
from .platforms import ProcessRecord, process_reader
from .processes import Ending, RunAs
from .session import Agent, Session, start
from .types import (AgentNotEnded, CancelNotSent, Fault, FaultKind, Given, SakshiAcpError, StartRefused, ToolCall, TurnResult,
                    Unsettable)
from .user_end import UserEndRefused, UserEndReport, UserEndUncertain, end_user

__version__ = "0.2.0"

__all__ = [
    "AGENTS", "Agent", "AgentNotEnded", "CancelNotSent", "Ending", "Fault", "FaultKind", "Given", "ProcessRecord", "RunAs",
    "SakshiAcpError", "Session", "StartRefused", "ToolCall", "TurnResult", "Unsettable", "UserEndRefused", "UserEndReport",
    "UserEndUncertain", "end_user", "process_reader", "start",
]
