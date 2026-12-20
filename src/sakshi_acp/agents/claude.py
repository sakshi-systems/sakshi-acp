"""Claude Code through ``claude-agent-acp``: nearly everything is set per session, through the
options the adapter passes to Claude Code."""

from __future__ import annotations

from ..permissions import ACP_KINDS
from ..rpc import RpcError
from ..types import FaultKind, Given
from .base import AgentProfile, text_content

QUOTA_KINDS = frozenset({"billing_error", "account_on_hold"})
TRANSIENT_KINDS = frozenset({"overloaded", "rate_limit", "server_error"})


class Claude(AgentProfile):
    name = "claude"
    command = ("claude-agent-acp",)
    model_option = "model"
    effort_option = "effort"

    def mode(self, given: Given) -> str:
        return "bypassPermissions"

    def session_params(self, given: Given) -> dict:
        for entry in (*(given.allowed_tools or ()), *(given.denied_tools or ())):
            if entry in ACP_KINDS:
                raise self.refuse(f"the ACP kind {entry!r} in a tool list",
                                  "by Claude's own tool names, which its tool lists take")
        params: dict = {}
        if given.system_prompt is not None:
            mode = "override" if given.system_prompt_mode == "replace" else "append"
            params["systemPrompt"] = {"mode": mode, "content": text_content(given.system_prompt)}
        options: dict = {}
        settings: dict = {}
        if given.allowed_tools is not None:
            options["tools"] = list(given.allowed_tools)
        if given.denied_tools is not None:
            options["disallowedTools"] = list(given.denied_tools)
        if given.tool_env is not None:
            options["env"] = dict(given.tool_env)
        if given.setting_sources is not None:
            options["settingSources"] = list(given.setting_sources)
        if given.skills is not None:
            options["skills"] = list(given.skills)
            if not given.skills:
                settings["disableBundledSkills"] = True
        if given.strict_mcp is not None:
            options["strictMcpConfig"] = given.strict_mcp
        if given.hooks is not None:
            settings["disableAllHooks"] = not given.hooks
        if given.auto_memory is not None:
            settings["autoMemoryEnabled"] = given.auto_memory
        if settings:
            options["settings"] = settings
        if options:
            params["_meta"] = {"claudeCode": {"options": options}}
        return params

    def fault_kind(self, error: RpcError) -> FaultKind:
        if error.code == -32003:
            return "quota"
        if error.code == -32603 and isinstance(error.data, dict):
            kind = error.data.get("errorKind")
            if not isinstance(kind, str):
                return "other"
            if kind in QUOTA_KINDS:
                return "quota"
            if kind in TRANSIENT_KINDS:
                return "transient"
        return "other"

    def resets_at(self, error: RpcError) -> str | None:
        if error.code == -32003 and isinstance(error.data, dict):
            return error.data.get("resetsAt")
        return None


CLAUDE = Claude()
