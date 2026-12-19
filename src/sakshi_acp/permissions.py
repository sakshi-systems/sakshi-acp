"""Answering an agent's permission request from the session's tool lists, by ACP tool kind."""

from __future__ import annotations

from typing import Sequence

ACP_KINDS = frozenset({"read", "edit", "delete", "move", "search", "execute", "think", "fetch",
                       "switch_mode", "other"})


def permitted(kind: object, allowed: Sequence[str] | None, denied: Sequence[str] | None) -> bool:
    """A list entry names an ACP tool kind. A denied kind is refused; with an allowed list, only the
    kinds it names pass. Under either list, the kind must be a nonempty string."""
    if allowed is None and denied is None:
        return True
    if not isinstance(kind, str) or not kind:
        return False
    if denied is not None and kind in denied:
        return False
    if allowed is not None and kind not in allowed:
        return False
    return True


def answer(params: dict, allowed: Sequence[str] | None, denied: Sequence[str] | None) -> dict:
    """Approve when policy permits and refuse otherwise, preferring a one-time option,
    then a standing option, then cancellation if neither is offered."""
    tool_call = params.get("toolCall")
    kind = tool_call.get("kind") if isinstance(tool_call, dict) else None
    if permitted(kind, allowed, denied):
        return _select(params, ("allow_once", "allow_always"))
    return refuse(params)


def refuse(params: dict) -> dict:
    """Prefer a one-time rejection, then a standing rejection, then cancellation."""
    return _select(params, ("reject_once", "reject_always"))


def _select(params: dict, wanted: tuple[str, ...]) -> dict:
    options = params.get("options") or []
    for option_kind in wanted:
        for option in options:
            if option.get("kind") == option_kind:
                return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
    return {"outcome": {"outcome": "cancelled"}}
