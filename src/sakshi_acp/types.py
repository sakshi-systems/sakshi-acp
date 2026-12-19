"""The values a caller gives a session and gets back from it."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Literal

FaultKind = Literal["quota", "transient", "other"]
PromptMode = Literal["replace", "append"]


class SakshiAcpError(Exception):
    """Base of every error the library raises."""


class CancelNotSent(SakshiAcpError):
    """The cancellation could not be sent immediately as a complete notification."""


@dataclass
class ToolCall:
    """A tool call as the agent streamed it: the name and kind it gave, its latest title and status."""

    id: str
    name: str | None
    kind: str | None
    title: str | None = None
    status: str | None = None


@dataclass
class Fault(SakshiAcpError):
    """A failed turn: its kind, the agent's raw error, and the tool calls the turn made before it failed."""

    kind: FaultKind
    error: dict
    tool_calls: list[ToolCall] = field(default_factory=list)
    resets_at: Any = None

    def __str__(self) -> str:
        return f"{self.kind}: {self.error.get('message')}"


@dataclass
class StartRefused(SakshiAcpError):
    """The agent refused to start or load a session, or one of its settings."""

    step: str
    error: dict

    def __str__(self) -> str:
        return f"{self.step} refused: {self.error.get('message')}"


@dataclass
class AgentNotEnded(SakshiAcpError):
    """Cleanup failed. Call close to retry against the same launch state."""

    diagnostic: str
    close: Callable[[], None]

    def __str__(self) -> str:
        return self.diagnostic


@dataclass
class Unsettable(SakshiAcpError):
    """A session asked for a value its agent cannot set per session."""

    agent: str
    value: str
    where: str

    def __str__(self) -> str:
        return f"{self.agent} cannot set {self.value} per session; it is set {self.where}"


@dataclass
class UnsupportedPlatform(SakshiAcpError):
    """The platform has no process reader."""

    platform: str

    def __str__(self) -> str:
        return f"Process reading on {self.platform!r} is unsupported. Supported platforms are macOS and Linux."


@dataclass(frozen=True)
class Given:
    """What a session is given besides its prompts. ``None`` leaves the agent's own behaviour.

    ``mcp_servers`` are ACP server descriptions, passed as the agent's ``session/new`` takes them.
    """

    system_prompt: str | None = None
    system_prompt_mode: PromptMode = "append"
    allowed_tools: tuple[str, ...] | None = None
    denied_tools: tuple[str, ...] | None = None
    tool_env: dict[str, str] | None = None
    setting_sources: tuple[str, ...] | None = None
    skills: tuple[str, ...] | None = None
    hooks: bool | None = None
    auto_memory: bool | None = None
    strict_mcp: bool | None = None
    mcp_servers: tuple[dict, ...] = ()


@dataclass
class TurnResult:
    """A turn that ended: its answer, why it stopped, its usage and the quota last announced."""

    text: str
    stop_reason: str
    usage: dict | None
    quota: dict | None
    tool_calls: list[ToolCall]
    cost: dict | None = None
