"""Answering an agent's permission request from the session's tool lists."""

from __future__ import annotations

from typing import Sequence


def tool_identity(tool_call: dict) -> tuple[str | None, str | None]:
    """The tool's name and kind as the agent gave them. Without a name field, the name is the part of
    the title before its first colon, as in ``write_file: notes.txt``."""
    name = tool_call.get("name")
    if not name:
        title = tool_call.get("title") or ""
        name = title.split(":", 1)[0].strip() or None
    return name, tool_call.get("kind")


def permitted(name: str | None, kind: str | None, allowed: Sequence[str] | None,
              denied: Sequence[str] | None) -> bool:
    """A list entry names a tool or a tool kind. A denied entry wins; with an allowed list, only what
    it names passes."""
    marks = {mark for mark in (name, kind) if mark}
    if denied and marks & set(denied):
        return False
    if allowed is not None and not marks & set(allowed):
        return False
    return True


def answer(params: dict, allowed: Sequence[str] | None, denied: Sequence[str] | None) -> dict:
    """The ``session/request_permission`` answer: a one-time approval for a permitted tool, a
    one-time refusal otherwise."""
    name, kind = tool_identity(params.get("toolCall") or {})
    wanted = ("allow_once", "allow_always") if permitted(name, kind, allowed, denied) \
        else ("reject_once", "reject_always")
    options = params.get("options") or []
    for option_kind in wanted:
        for option in options:
            if option.get("kind") == option_kind:
                return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
    return {"outcome": {"outcome": "cancelled"}}
