"""Codex through ``codex-acp``: only appended instructions are set per session; tools, environment
and loaded sources are set per agent process, in Codex's own configuration."""

from __future__ import annotations

from ..rpc import RpcError
from ..types import FaultKind, Given
from .base import AgentProfile, text_content

TRANSIENT_INFO = frozenset({"serverOverloaded", "rateLimitExceeded", "internalServerError"})
PER_PROCESS = "per agent process, in the configuration the Codex adapter is started with"


class Codex(AgentProfile):
    name = "codex"
    command = ("codex-acp",)
    model_option = "model"
    effort_option = "reasoning_effort"

    def mode(self, given: Given) -> str:
        return "agent-full-access"

    def session_params(self, given: Given) -> dict:
        if given.system_prompt is not None and given.system_prompt_mode == "replace":
            raise self.refuse("a replaced system prompt", PER_PROCESS + " (its base instructions)")
        for value, label in (("allowed_tools", "a restricted tool set"), ("denied_tools", "a deny list"),
                             ("tool_env", "the environment of its tools"),
                             ("setting_sources", "settings sources"), ("skills", "a skill list"),
                             ("hooks", "hooks"), ("auto_memory", "memory"),
                             ("strict_mcp", "dropping the user's own MCP servers")):
            if getattr(given, value) is not None:
                raise self.refuse(label, PER_PROCESS)
        params: dict = {}
        if given.system_prompt is not None:
            params["systemPrompt"] = {"mode": "append", "content": text_content(given.system_prompt)}
        return params

    def fault_kind(self, error: RpcError) -> FaultKind:
        if error.code == -32003:
            return "quota"
        if error.code == -32603 and isinstance(error.data, dict):
            info = error.data.get("codexErrorInfo")
            if isinstance(info, dict) and len(info) == 1:
                info = next(iter(info))
            if isinstance(info, str) and info in TRANSIENT_INFO:
                return "transient"
        return "other"

    def resets_at(self, error: RpcError) -> str | None:
        if error.code == -32003 and isinstance(error.data, dict):
            return error.data.get("resetsAt")
        return None


CODEX = Codex()
