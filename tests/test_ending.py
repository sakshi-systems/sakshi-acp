"""The ending order: input, terminate, kill the found tree as the agent's user, then the started process."""

from sakshi_acp.processes import Ending, RunAs, launch_argv, tree_under

RUN_AS = RunAs(prefix=("sudo", "-n", "-u", "<user>", "-H", "--"), path="/opt/bin:/usr/bin:/bin", start_dir="/srv/agent")

# The measured shape under a run-as prefix: the wrapper (100) holds the agent in its own group,
# and each tool runs in a group of its own.
TREE = [(100, 1, 100), (101, 100, 100), (102, 101, 100), (103, 102, 103), (104, 102, 104), (999, 1, 999)]


class FakeProcess:
    def __init__(self, events, exits_on):
        self.pid = 100
        self.events = events
        self.exits_on = exits_on
        self.returncode = None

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


def ending(events, alive):
    def listing():
        events.append("list")
        return [row for row in TREE if row[0] in alive]

    def kill_as(run_as, pids, groups):
        events.append(("kill-as", run_as.prefix, tuple(pids), tuple(groups)))
        alive.difference_update(pids)

    return Ending(input_grace=0.3, term_grace=0.3, list_processes=listing, kill_as=kill_as, sleep=lambda s: None)


def test_a_hung_agent_is_killed_as_its_user_before_its_wrapper():
    events, alive = [], {100, 101, 102, 103, 104, 999}
    process = FakeProcess(events, exits_on=None)
    ending(events, alive).end(process, lambda: events.append("close-input"), RUN_AS)
    kills = [e for e in events if isinstance(e, tuple)]
    assert kills == [("kill-as", RUN_AS.prefix, (101, 102, 103, 104), (103, 104))]
    order = [e if isinstance(e, str) else e[0] for e in events if e != "list"]
    assert order == ["close-input", "terminate", "kill-as", "kill-started-process"]
    assert events.index("list") < events.index("close-input")


def test_an_agent_that_exits_on_its_input_closing_needs_no_signal():
    events = []
    process = FakeProcess(events, exits_on="input")
    process.returncode = 0
    end = ending(events, alive=set())
    end.end(process, lambda: events.append("close-input"), RUN_AS)
    assert "terminate" not in events
    assert not any(isinstance(e, tuple) for e in events)
    assert "kill-started-process" not in events


def test_survivors_of_a_wrapper_that_exited_are_still_killed_as_the_agents_user():
    events, alive = [], {100, 101, 102, 103, 104}
    process = FakeProcess(events, exits_on="terminate")
    end = ending(events, alive)
    end.end(process, lambda: events.append("close-input"), RUN_AS)
    kills = [e for e in events if isinstance(e, tuple)]
    assert kills == [("kill-as", RUN_AS.prefix, (101, 102, 103, 104), (103, 104))]
    assert "kill-started-process" not in events


def test_the_tree_is_found_by_parent_links():
    assert sorted(row[0] for row in tree_under(100, TREE)) == [101, 102, 103, 104]


def test_the_agent_starts_under_the_prefix_from_an_enterable_directory():
    assert launch_argv(["hermes", "acp"], RUN_AS) == [
        "sudo", "-n", "-u", "<user>", "-H", "--", "env", "PATH=/opt/bin:/usr/bin:/bin",
        "/bin/sh", "-c", "cd /srv/agent && exec hermes acp"]
    assert launch_argv(["codex-acp"], None) == ["codex-acp"]
