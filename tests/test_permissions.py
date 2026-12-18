"""The deny list enforced through the permission answer, by ACP tool kind."""

import json

import pytest

from sakshi_acp import Given

OPTIONS = [{"optionId": "allow-once", "name": "Yes", "kind": "allow_once"},
           {"optionId": "allow-always", "name": "Always", "kind": "allow_always"},
           {"optionId": "reject", "name": "No", "kind": "reject_once"}]
COMMAND = {"toolCallId": "<call-id>", "title": "terminal: rm -rf build", "kind": "execute"}
EDIT = {"toolCallId": "<call-id>", "title": "write_file: <work>/notes.txt", "kind": "edit"}
NO_KIND = {"toolCallId": "<call-id>", "title": "something worded otherwise"}


def answered(fake, tool_call, given, options=OPTIONS):
    agent = fake("hermes", {"session/prompt": {"ask": {"toolCall": tool_call, "options": options},
                                               "result": {"stopReason": "end_turn"}}})
    session = agent.new_session("/work", model="small", effort="low", given=given)
    return json.loads(session.prompt("go").text)["outcome"]


@pytest.mark.parametrize("tool_call,given,option", [
    (COMMAND, Given(), "allow-once"),
    (COMMAND, Given(denied_tools=("execute",)), "reject"),
    (EDIT, Given(denied_tools=("execute",)), "allow-once"),
    (EDIT, Given(denied_tools=("edit",)), "reject"),
    (COMMAND, Given(allowed_tools=("read",)), "reject"),
    (COMMAND, Given(allowed_tools=("execute",)), "allow-once"),
    (COMMAND, Given(allowed_tools=("execute",), denied_tools=("execute",)), "reject"),
    (NO_KIND, Given(), "allow-once"),
    (NO_KIND, Given(denied_tools=("execute",)), "reject"),
])
def test_permission_is_answered_from_the_kind_alone(fake, tool_call, given, option):
    assert answered(fake, tool_call, given) == {"outcome": "selected", "optionId": option}


def test_a_session_with_tool_lists_runs_in_the_mode_that_asks(fake):
    agent = fake("hermes", {})
    agent.new_session("/work", model="small", effort="low", given=Given(denied_tools=("edit",)))
    modes = [r["params"]["modeId"] for r in agent.requests() if r["method"] == "session/set_mode"]
    assert modes == ["default"]


def test_without_a_refusal_option_the_request_is_cancelled(fake):
    assert answered(fake, COMMAND, Given(denied_tools=("execute",)), OPTIONS[:2]) == {"outcome": "cancelled"}
