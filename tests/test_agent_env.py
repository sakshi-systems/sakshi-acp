"""The agent-process environment reaches the started command, also across a prefix that resets it."""

import json
import os
import pty
import shlex
import subprocess
import sys

import pytest

import sakshi_acp
from sakshi_acp.processes import RunAs, launch_argv

from conftest import HERE


@pytest.fixture(autouse=True)
def guard_group_dispatch(monkeypatch):
    popen = subprocess.Popen

    def guarded(argv, *args, **kwargs):
        if "/bin/kill" in argv:
            pytest.fail("unexpected group signal dispatch")
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", guarded)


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


def test_a_direct_launch_inherits_when_environment_is_none(tmp_path, monkeypatch):
    monkeypatch.setenv("FROM_CALLER", "kept")
    env = started(tmp_path, None, None)
    assert env["FROM_CALLER"] == "kept"


@pytest.mark.parametrize("agent_env", [{}, {"HERMES_IGNORE_RULES": "1"}])
def test_a_direct_launch_uses_the_supplied_environment(tmp_path, monkeypatch, agent_env):
    monkeypatch.setenv("FROM_CALLER", "kept")
    env = started(tmp_path, None, agent_env)
    assert env == {"CODEX_CONFIG": None, "HERMES_IGNORE_RULES": agent_env.get("HERMES_IGNORE_RULES"),
                   "FROM_CALLER": None}


def test_the_wrapper_places_the_variables_after_path():
    run_as = RunAs(prefix=("sudo", "-n", "-u", "<user>", "-H", "--"), path="/opt/bin", start_dir="/srv/agent")
    argv = launch_argv(["codex-acp"], run_as, {"CODEX_HOME": "/srv/codex home"})
    assert argv[:-1] == [
        "sudo", "-n", "-u", "<user>", "-H", "--", "env", "PATH=/opt/bin", "CODEX_HOME=/srv/codex home",
        "/bin/sh", "-c"]
    assert argv[-1].endswith("exec codex-acp")
    assert "cd /srv/agent || exit 1" in argv[-1]


@pytest.mark.parametrize("name", ["", "A=B", "-i", "TWO WORDS"])
def test_a_malformed_name_is_refused(name):
    run_as = RunAs(prefix=("env", "-i"), path="/usr/bin", start_dir="/srv/agent")
    with pytest.raises(ValueError):
        launch_argv(["codex-acp"], run_as, {name: "1"})


@pytest.mark.parametrize("reply", ["go\nqueued ACP\n", "first ACP frame\n", ""])
def test_shell_passes_input_through_and_preserves_quoting(tmp_path, reply):
    cwd = tmp_path / "working dir's path"
    cwd.mkdir()
    marker = cwd / "command marker"
    literal = "a 'quoted' arg; $HOME"
    command = ["/bin/sh", "-c", 'printf "%s" "$1" > "$2" && exec /bin/cat',
               "shell", literal, marker.name]
    run_as = RunAs(("env", "-i"), os.defpath, str(cwd))
    argv = launch_argv(command, run_as)
    assert argv[-1].endswith(f"exec {shlex.join(command)}")
    assert launch_argv(command, None) == command
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as shell:
        try:
            output, _ = shell.communicate(reply, timeout=3)
        finally:
            if shell.poll() is None:
                shell.kill()
                shell.wait(timeout=3)
    assert shell.returncode == 0
    assert marker.read_text() == literal
    assert output == reply


@pytest.mark.parametrize("stream", ["stdin", "stdout"])
def test_shell_refuses_a_tty_on_each_stream(tmp_path, stream):
    marker = tmp_path / "command marker"
    run_as = RunAs(("env", "-i"), os.defpath, str(tmp_path))
    argv = launch_argv(["/usr/bin/touch", str(marker)], run_as)
    master, slave = pty.openpty()
    try:
        streams = dict.fromkeys(("stdin", "stdout"), subprocess.PIPE)
        streams[stream] = slave
        with subprocess.Popen(argv, **streams) as shell:
            try:
                output, _ = shell.communicate(timeout=3)
            finally:
                if shell.poll() is None:
                    shell.kill()
                    shell.wait(timeout=3)
        assert shell.returncode != 0
        assert not marker.exists()
        if stream == "stdin":
            assert output == b""
    finally:
        os.close(slave)
        os.close(master)


@pytest.mark.parametrize("stream", ["stdin", "stdout"])
def test_shell_refuses_a_regular_file_on_each_stream(tmp_path, stream):
    marker = tmp_path / "command marker"
    run_as = RunAs(("env", "-i"), os.defpath, str(tmp_path))
    argv = launch_argv(["/usr/bin/touch", str(marker)], run_as)
    with (tmp_path / "stream").open("w+b") as file:
        streams = dict.fromkeys(("stdin", "stdout"), subprocess.PIPE)
        streams[stream] = file
        result = subprocess.run(argv, **streams, timeout=3)
    assert result.returncode != 0
    assert not marker.exists()
