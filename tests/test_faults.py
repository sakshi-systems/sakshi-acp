"""The fault mapping per agent onto quota / transient / other."""

import pytest

from sakshi_acp import AGENTS, Fault
from sakshi_acp.rpc import RpcError

from conftest import fixture

CASES = [(agent, case) for agent, cases in fixture("errors.json").items() if not agent.startswith("_")
         for case in cases]


@pytest.mark.parametrize("agent,case", CASES, ids=[f"{a}: {c['case']}" for a, c in CASES])
def test_each_recorded_or_published_error_maps_to_its_kind(agent, case):
    error = case["error"]
    raw = RpcError(error["code"], error["message"], error.get("data"))
    assert AGENTS[agent].fault_kind(raw) == case["kind"]
    assert AGENTS[agent].resets_at(raw) == case.get("resets_at")


def test_a_failed_turn_raises_its_kind_with_the_raw_error_unchanged(fake):
    error = next(c["error"] for c in fixture("errors.json")["claude"] if c["case"] == "usage limit")
    agent = fake("claude", {"session/prompt": {"error": error}})
    session = agent.new_session("/work", model="small", effort="low")
    with pytest.raises(Fault) as raised:
        session.prompt("hello")
    assert raised.value.kind == "quota"
    assert raised.value.error == error
    assert raised.value.resets_at == "2026-12-21T21:00:00.000Z"


def test_an_unknown_session_on_load_is_a_fault_not_a_new_session(fake):
    error = {"code": -32002, "message": "Resource not found", "data": {"sessionId": "<session-id>"}}
    agent = fake("claude", {"session/load": {"error": error}})
    with pytest.raises(Fault) as raised:
        agent.load_session("<session-id>", "/work", model="small", effort="low")
    assert raised.value.kind == "other"
    assert not any(r["method"] == "session/new" for r in agent.requests())
