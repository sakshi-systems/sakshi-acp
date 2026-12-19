"""Every agent the library drives, by name. A further agent is one more module and one more entry here."""

from __future__ import annotations

from .base import AgentProfile
from .claude import CLAUDE
from .codex import CODEX
from .hermes import HERMES

AGENTS: dict[str, AgentProfile] = {profile.name: profile for profile in (CLAUDE, CODEX, HERMES)}


def profile(name: str) -> AgentProfile:
    try:
        return AGENTS[name]
    except KeyError:
        raise ValueError(f"unknown agent {name!r}; known: {', '.join(sorted(AGENTS))}") from None


__all__ = ["AGENTS", "AgentProfile", "profile"]
