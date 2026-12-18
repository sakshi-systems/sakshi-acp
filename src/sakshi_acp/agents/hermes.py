"""Hermes Agent through ``hermes acp``: per session only the working directory, MCP servers, the
model and the effort; prompt and tools live in its profile, and its tools run in its gateway."""

from __future__ import annotations

from ..permissions import ACP_KINDS
from ..rpc import RpcError
from ..types import FaultKind, Given
from .base import AgentProfile

PROFILE = "in the Hermes profile's configuration"


class Hermes(AgentProfile):
    name = "hermes"
    command = ("hermes", "acp")
    model_option = "model"
    effort_option = "reasoning_effort"

    def mode(self, given: Given) -> str:
        # Hermes asks before every command in any mode, but before file edits only in its
        # default mode, so a session with tool lists keeps every action behind the answer.
        if given.allowed_tools is not None or given.denied_tools is not None:
            return "default"
        return "dont_ask"

    def session_params(self, given: Given) -> dict:
        for value, label, where in (
                ("system_prompt", "a system prompt", PROFILE),
                ("tool_env", "the environment of its tools", "in the environment of the Hermes gateway"),
                ("setting_sources", "settings sources", PROFILE), ("skills", "a skill list", PROFILE),
                ("hooks", "hooks", PROFILE), ("strict_mcp", "dropping the profile's MCP servers", PROFILE),
                ("auto_memory", "memory", "per agent process, all context files and memory together")):
            if getattr(given, value) is not None:
                raise self.refuse(label, where)
        for entry in (*(given.allowed_tools or ()), *(given.denied_tools or ())):
            if entry not in ACP_KINDS:
                raise self.refuse(f"the tool name {entry!r} in a tool list",
                                  "by ACP tool kind, which its permission requests carry and its tool lists take")
        return {}

    def fault_kind(self, error: RpcError) -> FaultKind:
        return "other"


HERMES = Hermes()
