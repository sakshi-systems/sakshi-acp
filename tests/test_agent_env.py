"""The agent-process environment reaches the started command, also across a prefix that resets it."""

import json
import sys

import pytest

import sakshi_acp
from sakshi_acp.processes import RunAs, launch_argv

from conftest import HERE


def started(tmp_path, run_as, agent_env):
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"initialize": {"result": {"protocolVersion": 1}},
                                    "echo_env": ["CODEX_CONFIG", "HERMES_IGNORE_RULES", "FROM_CALLER"]}))
    command = [sys.executable, str(HERE / "fake_agent.py"), str(scenario), str(tmp_path / "log.jsonl")]
    with sakshi_acp.start("codex", run_as=run_as, agent_env=agent_env, command=command) as agent:
        return agent.info["env"]


def test_the_environment_crosses_a_prefix_that_resets_it(tmp_path, monkeypatch):
    monkeypatch.setenv("FROM_CALLER", "leaks")
    run_as = RunAs(prefix=("env", "-i"), path="/usr/bin:/bin", start_dir=str(tmp_path))
    env = started(tmp_path, run_as, {"CODEX_CONFIG": '{"features": {"shell_tool": false}}',
                                     "HERMES_IGNORE_RULES": "1"})
    assert env == {"CODEX_CONFIG": '{"features": {"shell_tool": false}}', "HERMES_IGNORE_RULES": "1",
                   "FROM_CALLER": None}


def test_without_a_prefix_the_environment_is_laid_over_the_callers(tmp_path, monkeypatch):
    monkeypatch.setenv("FROM_CALLER", "kept")
    env = started(tmp_path, None, {"HERMES_IGNORE_RULES": "1"})
    assert env == {"CODEX_CONFIG": None, "HERMES_IGNORE_RULES": "1", "FROM_CALLER": "kept"}


def test_the_wrapper_places_the_variables_after_path():
    run_as = RunAs(prefix=("sudo", "-n", "-u", "<user>", "-H", "--"), path="/opt/bin", start_dir="/srv/agent")
    assert launch_argv(["codex-acp"], run_as, {"CODEX_HOME": "/srv/codex home"}) == [
        "sudo", "-n", "-u", "<user>", "-H", "--", "env", "PATH=/opt/bin", "CODEX_HOME=/srv/codex home",
        "/bin/sh", "-c", "cd /srv/agent && exec codex-acp"]


@pytest.mark.parametrize("name", ["", "A=B", "-i", "TWO WORDS"])
def test_a_malformed_name_is_refused(name):
    run_as = RunAs(prefix=("env", "-i"), path="/usr/bin", start_dir="/srv/agent")
    with pytest.raises(ValueError):
        launch_argv(["codex-acp"], run_as, {name: "1"})
