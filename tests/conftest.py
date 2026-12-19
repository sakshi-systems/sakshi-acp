import json
import sys
from pathlib import Path

import pytest

import sakshi_acp

HERE = Path(__file__).parent
FIXTURES = HERE / "fixtures"

SESSION = {"sessionId": "<session-id>", "configOptions": [
    {"id": "model", "options": [{"value": "small"}, {"value": "large"}]},
    {"id": "effort", "options": [{"value": "low"}, {"value": "high"}]},
    {"id": "reasoning_effort", "options": [{"value": "low"}, {"value": "high"}]},
]}


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def fake(tmp_path):
    """Start a library agent of the given name against the scripted fake agent."""
    agents = []

    def run(agent_name, scenario):
        scenario = {"initialize": {"result": {"protocolVersion": 1}}, "session/new": {"result": SESSION},
                    **scenario}
        scenario_path = tmp_path / f"scenario-{len(agents)}.json"
        scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
        log_path = tmp_path / f"log-{len(agents)}.jsonl"
        agent = sakshi_acp.start(agent_name, command=[sys.executable, str(HERE / "fake_agent.py"),
                                                      str(scenario_path), str(log_path)])
        agent.requests = lambda: [json.loads(line) for line in log_path.read_text().splitlines()]
        agents.append(agent)
        return agent

    yield run
    for agent in agents:
        agent.close()
