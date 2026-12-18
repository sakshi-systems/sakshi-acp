"""The deny list enforced through the permission answer."""

import json

import pytest

from sakshi_acp import Given

OPTIONS = [{"optionId": "allow-once", "name": "Yes", "kind": "allow_once"},
           {"optionId": "allow-always", "name": "Always", "kind": "allow_always"},
           {"optionId": "reject", "name": "No", "kind": "reject_once"}]
HERMES_COMMAND = {"toolCallId": "<call-id>", "title": "terminal: rm -rf build", "kind": "execute"}
CLAUDE_BASH = {"toolCallId": "<call-id>", "name": "Bash", "title": "printf 'hi' > hello.txt", "kind": "execute",
               "status": "pending"}


def answered(fake, agent_name, tool_call, given):
    agent = fake(agent_name, {"session/prompt": {"ask": {"toolCall": tool_call, "options": OPTIONS},
                                                 "result": {"stopReason": "end_turn"}}})
    session = agent.new_session("/work", model="small", effort="low", given=given)
    return json.loads(session.prompt("go").text)["outcome"]


@pytest.mark.parametrize("given,option", [
    (Given(), "allow-once"),
    (Given(denied_tools=("terminal",)), "reject"),
    (Given(denied_tools=("execute",)), "reject"),
    (Given(allowed_tools=("read_file",)), "reject"),
    (Given(allowed_tools=("terminal",)), "allow-once"),
    (Given(allowed_tools=("terminal",), denied_tools=("execute",)), "reject"),
])
def test_hermes_permission_is_answered_from_the_tool_lists(fake, given, option):
    assert answered(fake, "hermes", HERMES_COMMAND, given) == {"outcome": "selected", "optionId": option}


def test_a_hermes_session_with_tool_lists_runs_in_the_mode_that_asks(fake):
    agent = fake("hermes", {})
    agent.new_session("/work", model="small", effort="low", given=Given(denied_tools=("terminal",)))
    modes = [r["params"]["modeId"] for r in agent.requests() if r["method"] == "session/set_mode"]
    assert modes == ["default"]


def test_a_named_tool_is_refused_by_its_name(fake):
    outcome = answered(fake, "claude", CLAUDE_BASH, Given(denied_tools=("Bash",)))
    assert outcome == {"outcome": "selected", "optionId": "reject"}


def test_without_a_refusal_option_the_request_is_cancelled(fake):
    agent = fake("hermes", {"session/prompt": {"ask": {"toolCall": HERMES_COMMAND, "options": OPTIONS[:2]},
                                               "result": {"stopReason": "end_turn"}}})
    session = agent.new_session("/work", model="small", effort="low", given=Given(denied_tools=("terminal",)))
    assert json.loads(session.prompt("go").text)["outcome"] == {"outcome": "cancelled"}
