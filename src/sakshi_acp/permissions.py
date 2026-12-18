"""Answering an agent's permission request from the session's tool lists, by ACP tool kind."""

from __future__ import annotations

from typing import Sequence

ACP_KINDS = frozenset({"read", "edit", "delete", "move", "search", "execute", "think", "fetch",
                       "switch_mode", "other"})


def permitted(kind: str | None, allowed: Sequence[str] | None, denied: Sequence[str] | None) -> bool:
    """A list entry names an ACP tool kind. A denied kind is refused; with an allowed list, only the
    kinds it names pass. Under either list, a request that carries no kind is refused."""
    if (allowed is not None or denied) and not kind:
        return False
    if denied and kind in denied:
        return False
    if allowed is not None and kind not in allowed:
        return False
    return True


def answer(params: dict, allowed: Sequence[str] | None, denied: Sequence[str] | None) -> dict:
    """The ``session/request_permission`` answer: a one-time approval for a permitted kind, a
    one-time refusal otherwise."""
    kind = (params.get("toolCall") or {}).get("kind")
    wanted = ("allow_once", "allow_always") if permitted(kind, allowed, denied) \
        else ("reject_once", "reject_always")
    options = params.get("options") or []
    for option_kind in wanted:
        for option in options:
            if option.get("kind") == option_kind:
                return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
    return {"outcome": {"outcome": "cancelled"}}
