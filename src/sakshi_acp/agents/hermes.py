"""Hermes Agent through ``hermes acp`` supports a per-session working directory, MCP servers, model,
effort and editor approval policy. Prompt and toolsets live in the profile, and tools run in the gateway."""

from __future__ import annotations

from ..rpc import RpcError
from ..types import FaultKind, Given
from .base import AgentProfile

PROFILE = "in the Hermes profile's configuration"
TOOLSETS = "in the Hermes profile's toolsets"


class Hermes(AgentProfile):
    name = "hermes"
    command = ("hermes", "acp")
    model_option = "model"
    effort_option = "reasoning_effort"

    def mode(self, given: Given) -> str:
        # Default routes editor approvals through the client for sessions with a supplied list.
        # Without a list, dont_ask auto-approves editor changes except on sensitive paths.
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
        if given.allowed_tools is not None:
            raise self.refuse(f"the allowed tool list {given.allowed_tools!r}", TOOLSETS)
        for entry in given.denied_tools or ():
            if entry != "edit":
                raise self.refuse(f"the denied tool {entry!r}", TOOLSETS)
        return {}

    def fault_kind(self, error: RpcError) -> FaultKind:
        return "other"


HERMES = Hermes()
