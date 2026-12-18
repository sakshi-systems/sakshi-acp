"""The tool calls a fault carries: every call the turn streamed before it failed, as the agent gave it."""

import pytest

from sakshi_acp import Fault

from conftest import fixture

ERROR = {"code": -32603, "message": "Internal error", "data": {"errorKind": "server_error"}}


@pytest.mark.parametrize("agent_name", ["claude", "codex", "hermes"])
def test_a_fault_carries_the_streamed_tool_calls(fake, agent_name):
    case = fixture("tool_calls.json")[agent_name]
    agent = fake(agent_name, {"session/prompt": {"updates": case["updates"], "error": ERROR}})
    session = agent.new_session("/work", model="small", effort="low")
    with pytest.raises(Fault) as raised:
        session.prompt("go")
    got = [{"id": c.id, "name": c.name, "kind": c.kind, "title": c.title, "status": c.status}
           for c in raised.value.tool_calls]
    assert got == case["calls"]


def test_a_turn_that_ends_reports_its_calls_too(fake):
    case = fixture("tool_calls.json")["codex"]
    agent = fake("codex", {"session/prompt": {"updates": case["updates"], "result": {"stopReason": "end_turn"}}})
    session = agent.new_session("/work", model="small", effort="low")
    result = session.prompt("go")
    assert [c.name for c in result.tool_calls] == [c["name"] for c in case["calls"]]
