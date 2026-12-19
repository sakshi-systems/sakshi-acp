"""The per-agent option names for model and effort, and the agent's least-asking mode."""

import pytest

from sakshi_acp import Given, StartRefused

EXPECTED = {
    "claude": ("bypassPermissions", "model", "effort"),
    "codex": ("agent-full-access", "model", "reasoning_effort"),
    "hermes": ("dont_ask", "model", "reasoning_effort"),
}


@pytest.mark.parametrize("agent_name", sorted(EXPECTED))
def test_model_and_effort_go_to_the_agents_own_option_names(fake, agent_name):
    mode, model_option, effort_option = EXPECTED[agent_name]
    agent = fake(agent_name, {})
    session = agent.new_session("/work", model="large", effort="high")
    sent = [(r["method"], r["params"]) for r in agent.requests()]
    assert ("session/set_mode", {"sessionId": session.id, "modeId": mode}) in sent
    assert ("session/set_config_option", {"sessionId": session.id, "configId": model_option, "value": "large"}) in sent
    assert ("session/set_config_option", {"sessionId": session.id, "configId": effort_option, "value": "high"}) in sent
    assert session.models == ["small", "large"]
    assert session.efforts == ["low", "high"]


@pytest.mark.parametrize("denied_tools", [(), ("edit",), ("edit", "edit")])
def test_hermes_uses_default_mode_with_a_deny_list(fake, denied_tools):
    agent = fake("hermes", {})
    session = agent.new_session("/work", model="small", effort="low", given=Given(denied_tools=denied_tools))
    modes = [r["params"] for r in agent.requests() if r["method"] == "session/set_mode"]
    assert modes == [{"sessionId": session.id, "modeId": "default"}]


def test_a_model_the_agent_refuses_fails_the_start(fake):
    error = {"code": -32602, "message": "Invalid params: Invalid value for config option model: no-such-model. Model 'no-such-model' not found"}
    agent = fake("claude", {"session/set_config_option": {"error": error}})
    with pytest.raises(StartRefused) as raised:
        agent.new_session("/work", model="no-such-model", effort="low")
    assert raised.value.error["code"] == -32602
