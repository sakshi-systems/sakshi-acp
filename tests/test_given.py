"""A given-context value an agent cannot set per session is refused at the start, before the agent is asked."""

from unittest.mock import Mock

import pytest

from sakshi_acp import Given, Unsettable

REFUSED = [
    ("codex", Given(system_prompt="Be brief.", system_prompt_mode="replace"), "per agent process"),
    ("codex", Given(denied_tools=("shell",)), "per agent process"),
    ("codex", Given(tool_env={"A": "1"}), "per agent process"),
    ("codex", Given(setting_sources=("project",)), "per agent process"),
    ("hermes", Given(system_prompt="Be brief."), "profile"),
    ("hermes", Given(tool_env={"A": "1"}), "gateway"),
    ("hermes", Given(skills=()), "profile"),
    ("claude", Given(denied_tools=("execute",)), "Claude's own tool names"),
    ("claude", Given(allowed_tools=("Read", "edit")), "Claude's own tool names"),
]


@pytest.mark.parametrize("agent_name,given,where", REFUSED)
def test_an_unsettable_value_is_refused_naming_where_it_is_set(fake, agent_name, given, where):
    agent = fake(agent_name, {})
    with pytest.raises(Unsettable) as raised:
        agent.new_session("/work", model="small", effort="low", given=given)
    assert where in raised.value.where
    assert not any(r["method"] == "session/new" for r in agent.requests())


@pytest.mark.parametrize("entry_point,args", [
    ("new_session", ("/work",)),
    ("load_session", ("<session-id>", "/work")),
])
@pytest.mark.parametrize("given,rejected", [
    (Given(allowed_tools=()), ()),
    (Given(allowed_tools=("edit",)), ("edit",)),
    (Given(denied_tools=("terminal",)), "terminal"),
    (Given(denied_tools=("edit", "read")), "read"),
])
def test_hermes_refuses_unsupported_tool_lists_before_rpc(
        fake, monkeypatch, entry_point, args, given, rejected):
    agent = fake("hermes", {})
    request = Mock(wraps=agent.connection.request)
    monkeypatch.setattr(agent.connection, "request", request)

    with pytest.raises(Unsettable) as raised:
        getattr(agent, entry_point)(*args, model="small", effort="low", given=given)

    assert raised.value.agent == "hermes"
    assert repr(rejected) in raised.value.value
    assert "Hermes profile's toolsets" in raised.value.where
    request.assert_not_called()


def test_claude_carries_every_value_per_session(fake):
    agent = fake("claude", {})
    given = Given(system_prompt="Be brief.", system_prompt_mode="replace", allowed_tools=("Read",),
                  denied_tools=("Bash",), tool_env={"A": "1"}, setting_sources=("user",), skills=(),
                  hooks=False, auto_memory=False, strict_mcp=True)
    agent.new_session("/work", model="small", effort="low", given=given)
    params = next(r["params"] for r in agent.requests() if r["method"] == "session/new")
    assert params["systemPrompt"] == {"mode": "override", "content": [{"type": "text", "text": "Be brief."}]}
    assert params["_meta"]["claudeCode"]["options"] == {
        "tools": ["Read"], "disallowedTools": ["Bash"], "env": {"A": "1"}, "settingSources": ["user"],
        "skills": [], "strictMcpConfig": True,
        "settings": {"disableBundledSkills": True, "disableAllHooks": True, "autoMemoryEnabled": False}}


def test_codex_takes_an_appended_prompt(fake):
    agent = fake("codex", {})
    agent.new_session("/work", model="small", effort="low", given=Given(system_prompt="Be brief."))
    params = next(r["params"] for r in agent.requests() if r["method"] == "session/new")
    assert params["systemPrompt"] == {"mode": "append", "content": [{"type": "text", "text": "Be brief."}]}
