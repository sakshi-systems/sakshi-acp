"""Proof-based cleanup with controlled records, clocks and signals."""

import signal
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from sakshi_acp import AgentNotEnded, Ending, RunAs, processes
from sakshi_acp.platforms import ProcessRecord

RUN_AS = RunAs(prefix=("prefix", "--"), path="/usr/bin:/bin", start_dir="/srv/agent")
RECORD = ProcessRecord(101, 100, 501, 1234, "agent")


class Machine:
    pid = 100
    returncode = None

    def __init__(self):
        self.record = RECORD
        self.events = []
        self.now = 0.0
        self.reap_timeout = False
        self.exits_on = None
        self.read_error = None
        self.kill_error = None

    def poll(self):
        self.events.append("poll")
        return self.returncode

    def read(self, pid):
        assert pid == RECORD.pid
        assert self.events[-1] == "poll"
        self.events.append("read")
        if self.read_error:
            raise self.read_error
        return self.record

    def close_input(self):
        self.events.append("close-input")
        if self.exits_on == "input":
            self.record = None

    def terminate(self):
        self.events.append("terminate")
        if self.exits_on == "terminate":
            self.record = None
        self.returncode = -15

    def kill(self, pid, sig):
        assert self.record == RECORD
        assert self.events[-1] == "read"
        assert (pid, sig) == (RECORD.pid, signal.SIGKILL)
        self.events.append("kill")
        if self.exits_on in ("kill", "race"):
            self.record = None
        if self.kill_error:
            raise self.kill_error

    def sleep(self, duration):
        self.now += duration

    def wait(self, *, timeout):
        assert timeout == 5
        self.events.append("reap")
        if self.reap_timeout:
            raise subprocess.TimeoutExpired("wrapper", timeout)

    def end(self, run_as=None):
        def retry():
            self.end(run_as)

        Ending(input_grace=0.2, term_grace=0.3).end(
            self, self.close_input, run_as, self, RECORD, retry=retry)

    def actions(self):
        return [event for event in self.events if event not in ("poll", "read")]


@pytest.fixture
def machine(monkeypatch):
    machine = Machine()
    monkeypatch.setattr(processes, "time", SimpleNamespace(monotonic=lambda: machine.now, sleep=machine.sleep))
    monkeypatch.setattr(processes, "os", SimpleNamespace(kill=machine.kill))
    return machine


@pytest.mark.parametrize(("exits_on", "signals"), [("input", []), ("terminate", ["terminate"])])
def test_graceful_exit(machine, exits_on, signals):
    machine.exits_on = exits_on
    machine.end()
    assert machine.actions() == ["close-input", *signals, "reap"]


def test_a_live_child_is_killed_after_its_wrapper_exits(machine):
    machine.exits_on = "kill"
    machine.record = replace(RECORD, parent=1)
    machine.end()
    assert machine.actions() == ["close-input", "terminate", "kill", "reap"]
    assert machine.now == pytest.approx(0.5)


def test_wrapper_already_reaped(machine):
    machine.returncode = 0
    machine.exits_on = "kill"
    machine.end()
    assert machine.actions() == ["close-input", "kill", "reap"]


def test_reused_pid_proves_the_original_exited(machine):
    machine.record = replace(RECORD, started=RECORD.started + 1)
    machine.end()
    assert machine.actions() == ["close-input", "reap"]


def test_unreadable_identity_is_retriable(machine):
    machine.read_error = PermissionError("unreadable identity")
    with pytest.raises(AgentNotEnded, match="unreadable identity") as failure:
        machine.end()
    assert machine.actions() == ["close-input"]
    machine.read_error = None
    machine.exits_on = "input"
    failure.value.close()
    assert machine.actions()[-2:] == ["close-input", "reap"]


@pytest.mark.parametrize("disappears", [True, False])
def test_kill_lookup_race_requires_fresh_evidence(machine, disappears):
    machine.kill_error = ProcessLookupError()
    if disappears:
        machine.exits_on = "race"
        machine.end()
        assert machine.events[-4:] == ["kill", "poll", "read", "reap"]
    else:
        with pytest.raises(AgentNotEnded, match="timed out proving"):
            machine.end()


def test_kill_permission_denial(machine):
    machine.kill_error = PermissionError("permission denied")
    with pytest.raises(AgentNotEnded, match="permission denied"):
        machine.end()


@pytest.mark.parametrize("outcome", ["success", "failure", "timeout"])
def test_run_as_kill_uses_a_checked_bounded_helper(machine, monkeypatch, outcome):
    def run(argv, *, timeout, check, stdout, stderr):
        machine.events.append("helper")
        assert argv == [*RUN_AS.prefix, "/bin/kill", "-KILL", str(RECORD.pid)]
        assert timeout == 5 and check
        if outcome == "failure":
            raise subprocess.CalledProcessError(1, argv)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        machine.record = None

    monkeypatch.setattr(processes.subprocess, "run", run)
    if outcome == "success":
        machine.end(RUN_AS)
        assert machine.actions() == ["close-input", "terminate", "helper", "reap"]
    else:
        with pytest.raises(AgentNotEnded, match="helper (exited|timed out)"):
            machine.end(RUN_AS)
        assert machine.actions() == ["close-input", "terminate", "helper"]


def test_successful_kill_without_disappearance_times_out(machine):
    with pytest.raises(AgentNotEnded, match="timed out proving"):
        machine.end()
    assert machine.now == pytest.approx(5.5)


def test_wrapper_reap_is_bounded(machine):
    machine.exits_on = "input"
    machine.reap_timeout = True
    with pytest.raises(AgentNotEnded, match="timed out reaping"):
        machine.end()
