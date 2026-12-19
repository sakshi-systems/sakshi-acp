"""The deny list enforced through the permission answer, by ACP tool kind."""

import json

import pytest

from sakshi_acp import Given
from sakshi_acp.permissions import answer

OPTIONS = [{"optionId": "allow-once", "name": "Yes", "kind": "allow_once"},
           {"optionId": "allow-always", "name": "Always", "kind": "allow_always"},
           {"optionId": "reject", "name": "No", "kind": "reject_once"}]
COMMAND = {"toolCallId": "<call-id>", "title": "terminal: rm -rf build", "kind": "execute"}
EDIT = {"toolCallId": "<call-id>", "title": "write_file: <work>/notes.txt", "kind": "edit"}
NO_KIND = {"toolCallId": "<call-id>", "title": "something worded otherwise"}


@pytest.mark.parametrize("params", [
    pytest.param({}, id="absent-tool-call"),
    pytest.param({"toolCall": None}, id="null-tool-call"),
    pytest.param({"toolCall": ["execute"]}, id="malformed-tool-call"),
    pytest.param({"toolCall": NO_KIND}, id="missing-kind"),
    pytest.param({"toolCall": {"kind": ""}}, id="empty-kind"),
    pytest.param({"toolCall": {"kind": 0}}, id="falsy-non-string-kind"),
    pytest.param({"toolCall": {"kind": True}}, id="truthy-non-string-kind"),
    pytest.param({"toolCall": {"kind": ["execute"]}}, id="list-kind"),
])
@pytest.mark.parametrize("allowed,denied,option", [
    (None, None, "allow-once"),
    (("execute",), None, "reject"),
    ((), None, "reject"),
    (None, ("execute",), "reject"),
    (None, (), "reject"),
])
def test_permission_for_an_unidentified_tool(params, allowed, denied, option):
    assert answer({**params, "options": OPTIONS}, allowed, denied) == {
        "outcome": {"outcome": "selected", "optionId": option}
    }


@pytest.mark.parametrize("allowed,denied,option", [
    (None, None, "allow-once"),
    (("execute",), None, "allow-once"),
    (("Execute",), None, "reject"),
    ((), None, "reject"),
    (None, ("execute",), "reject"),
    (None, ("edit",), "allow-once"),
    (None, (), "allow-once"),
    (("execute",), ("execute",), "reject"),
])
def test_permission_for_an_identified_tool(allowed, denied, option):
    assert answer({"toolCall": COMMAND, "options": OPTIONS}, allowed, denied) == {
        "outcome": {"outcome": "selected", "optionId": option}
    }


REJECT_ALWAYS = {"optionId": "reject-always", "name": "Never", "kind": "reject_always"}


@pytest.mark.parametrize("options,option", [
    ([REJECT_ALWAYS, *OPTIONS], "reject"),
    ([*OPTIONS[:2], REJECT_ALWAYS], "reject-always"),
])
def test_refusal_prefers_a_one_time_rejection(options, option):
    assert answer({"toolCall": NO_KIND, "options": options}, None, ()) == {
        "outcome": {"outcome": "selected", "optionId": option}
    }


def answered(fake, tool_call, given, options=OPTIONS, **overrides):
    ask = {"toolCall": tool_call, "options": options, **overrides}
    agent = fake("hermes", {"session/prompt": {"ask": ask,
                                               "result": {"stopReason": "end_turn"}}})
    session = agent.new_session("/work", model="small", effort="low", given=given)
    return json.loads(session.prompt("go").text)["outcome"]


@pytest.mark.parametrize("tool_call,given,option", [
    (NO_KIND, Given(), "allow-once"),
    (EDIT, Given(denied_tools=()), "allow-once"),
    (NO_KIND, Given(denied_tools=()), "reject"),
    (EDIT, Given(denied_tools=("edit",)), "reject"),
])
def test_hermes_permission_uses_the_session_policy(fake, tool_call, given, option):
    assert answered(fake, tool_call, given) == {"outcome": "selected", "optionId": option}


def test_a_session_with_tool_lists_runs_in_the_mode_that_asks(fake):
    agent = fake("hermes", {})
    agent.new_session("/work", model="small", effort="low", given=Given(denied_tools=("edit",)))
    modes = [r["params"]["modeId"] for r in agent.requests() if r["method"] == "session/set_mode"]
    assert modes == ["default"]


def test_without_a_refusal_option_the_request_is_cancelled(fake):
    assert answered(fake, EDIT, Given(denied_tools=("edit",)), OPTIONS[:2]) == {"outcome": "cancelled"}


@pytest.mark.parametrize("session_id,options,expected", [
    ("unknown", OPTIONS, {"outcome": "selected", "optionId": "reject"}),
    (["invalid"], OPTIONS[:2], {"outcome": "cancelled"}),
])
def test_unowned_permission_never_uses_the_prompt_owners_policy(fake, session_id, options, expected):
    assert answered(fake, ["malformed"], Given(), options, sessionId=session_id) == expected
