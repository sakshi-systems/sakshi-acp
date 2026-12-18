"""The ending order: input, terminate, kill the found tree as the agent's user, then the started process."""

import pytest

from sakshi_acp import processes
from sakshi_acp.processes import Ending, RunAs, launch_argv, still_ours, tree_under

RUN_AS = RunAs(prefix=("sudo", "-n", "-u", "<user>", "-H", "--"), path="/opt/bin:/usr/bin:/bin", start_dir="/srv/agent")

# The measured shape under a run-as prefix: the wrapper (100) holds the agent in its own group,
# and each tool runs in a group of its own.
TREE = [(100, 1, 100), (101, 100, 100), (102, 101, 100), (103, 102, 103), (104, 102, 104), (999, 1, 999)]


class FakeProcess:
    def __init__(self, events, exits_on):
        self.pid = 100
        self.events = events
        self.exits_on = exits_on
        self.returncode = 0 if exits_on == "input" else None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.events.append("terminate")
        if self.exits_on == "terminate":
            self.returncode = -15

    def kill(self):
        self.events.append("kill-started-process")
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


@pytest.fixture
def machine(monkeypatch):
    """The process table and the kills, as the ending sees them."""
    state = {"events": [], "rows": list(TREE)}

    def listing():
        state["events"].append("list")
        return list(state["rows"])

    def kill_as(run_as, pids, groups):
        state["events"].append(("kill-as", run_as.prefix, tuple(pids), tuple(groups)))
        state["rows"] = [row for row in state["rows"] if row[0] not in pids]

    monkeypatch.setattr(processes, "list_processes", listing)
    monkeypatch.setattr(processes, "kill_as", kill_as)
    monkeypatch.setattr(processes.time, "sleep", lambda seconds: None)
    return state


def end(state, exits_on):
    process = FakeProcess(state["events"], exits_on)
    Ending(input_grace=0.3, term_grace=0.3).end(process, lambda: state["events"].append("close-input"), RUN_AS)
    return [e for e in state["events"] if isinstance(e, tuple)]


def test_a_hung_agent_is_killed_as_its_user_before_its_wrapper(machine):
    kills = end(machine, exits_on=None)
    assert kills == [("kill-as", RUN_AS.prefix, (101, 102, 103, 104), (103, 104))]
    order = [e if isinstance(e, str) else e[0] for e in machine["events"] if e != "list"]
    assert order == ["close-input", "terminate", "kill-as", "kill-started-process"]
    assert machine["events"].index("list") < machine["events"].index("close-input")


def test_an_agent_that_exits_on_its_input_closing_needs_no_signal(machine):
    machine["rows"] = [(999, 1, 999)]
    assert end(machine, exits_on="input") == []
    assert "terminate" not in machine["events"] and "kill-started-process" not in machine["events"]


def test_survivors_of_a_wrapper_that_exited_are_still_killed_as_the_agents_user(machine):
    kills = end(machine, exits_on="terminate")
    assert kills == [("kill-as", RUN_AS.prefix, (101, 102, 103, 104), (103, 104))]
    assert "kill-started-process" not in machine["events"]


def test_a_reused_process_id_is_left_alone():
    found = [(101, 100, 100), (102, 101, 100), (103, 102, 103)]
    now = [(101, 1, 100),          # orphaned agent, its group unchanged: still ours
           (102, 101, 100),        # unchanged
           (103, 1, 777)]          # the id now belongs to an unrelated process
    assert still_ours(found, now, root=100) == [(101, 1, 100), (102, 101, 100)]


def test_a_child_that_changed_its_group_is_kept_by_its_parent_chain():
    found = [(101, 100, 100), (103, 101, 103)]
    assert still_ours(found, [(101, 100, 100), (103, 101, 555)], root=100) == [(101, 100, 100), (103, 101, 555)]


def test_the_tree_is_found_by_parent_links():
    assert sorted(row[0] for row in tree_under(100, TREE)) == [101, 102, 103, 104]


def test_the_agent_starts_under_the_prefix_from_an_enterable_directory():
    assert launch_argv(["hermes", "acp"], RUN_AS) == [
        "sudo", "-n", "-u", "<user>", "-H", "--", "env", "PATH=/opt/bin:/usr/bin:/bin",
        "/bin/sh", "-c", "cd /srv/agent && exec hermes acp"]
    assert launch_argv(["codex-acp"], None) == ["codex-acp"]
