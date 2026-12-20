"""Shutdown ordering through Agent.close with inert children and signal helpers."""

import math
import subprocess
from collections import deque
from types import SimpleNamespace

import pytest

from sakshi_acp import AgentNotEnded, Ending, RunAs, processes, session

RUN_AS = RunAs(("prefix", "--"), "/usr/bin:/bin", "/work")
TIMEOUT = subprocess.TimeoutExpired("fixture", 0)
GRACES = [("child-wait", 0.2), "term", ("child-wait", 0.3)]
FINAL_WAIT = ("child-wait", 5)


class Child:
    def __init__(self, results, pid=100):
        self.pid = pid
        self.results = deque(results)
        self.events = []
        self.stdin = SimpleNamespace(close=lambda: self.events.append("input"))
        self.stdout = SimpleNamespace(close=lambda: self.events.append("output"))

    def wait(self, *, timeout):
        self.events.append(("child-wait", timeout))
        result = self.results.popleft()
        if isinstance(result, BaseException):
            raise result
        self.returncode = result
        return result

    def terminate(self):
        self.events.append("term")

    def kill(self):
        self.events.append("kill")


@pytest.fixture
def agent_for(monkeypatch):
    def unexpected_helper(*args, **kwargs):
        pytest.fail("unexpected group signal dispatch")

    monkeypatch.setattr(processes.subprocess, "Popen", unexpected_helper)
    monkeypatch.setattr(session, "Connection", lambda child, *args, **kwargs: SimpleNamespace(
        close_input=lambda: child.events.append("input"),
        close_stdout=lambda: child.events.append("output"),
        start_workers=lambda: None,
        request=lambda *args, deadline=None: {},
    ))

    def start(child, *, run_as=RUN_AS, ending=None):
        monkeypatch.setattr(session, "spawn", lambda *args: child)
        return session.start("claude", run_as=run_as, ending=ending or Ending(0.2, 0.3))

    return start


def install_helper(monkeypatch, child, *results, launch_error=None):
    outcomes = iter(results)

    def wait(*, timeout):
        child.events.append(("helper-wait", timeout))
        outcome = next(outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def launch(argv, *, stdin, stdout, stderr, start_new_session):
        assert start_new_session is True
        assert (stdin, stdout, stderr) == (subprocess.DEVNULL,) * 3
        assert argv == [*RUN_AS.prefix, "/bin/kill", "-KILL", "--", f"-{child.pid}"]
        child.events.append("helper")
        if launch_error is not None:
            raise launch_error
        return SimpleNamespace(wait=wait)

    monkeypatch.setattr(processes.subprocess, "Popen", launch)


def interrupt_helper_assignment(monkeypatch, *, after_store):
    interrupt = KeyboardInterrupt("interrupted while recording the helper")
    original_setattr = processes.Shutdown.__setattr__
    armed = True

    def assign(shutdown, name, value):
        nonlocal armed
        if armed and name == "_helper" and value is not None:
            armed = False
            if after_store:
                original_setattr(shutdown, name, value)
            raise interrupt
        original_setattr(shutdown, name, value)

    monkeypatch.setattr(processes.Shutdown, "__setattr__", assign)
    return interrupt


@pytest.mark.parametrize(("results", "events"), [
    ([0], [("child-wait", 0.2)]),
    ([TIMEOUT, -15], GRACES),
])
def test_successful_wait_stops_escalation(agent_for, results, events):
    child = Child(results)
    agent = agent_for(child)
    agent.close()
    agent.close()
    assert agent.ended
    assert child.events == ["input", *events, "output"]


def test_direct_kill_after_two_graces(agent_for):
    child = Child([TIMEOUT, TIMEOUT, -9])
    agent = agent_for(child, run_as=None)
    agent.close()
    assert child.events == ["input", *GRACES, "kill", FINAL_WAIT, "output"]


@pytest.mark.parametrize("pid", [-10, -1, 0, 1, True, 2.0, "100"])
def test_invalid_group_id_blocks_dispatch(agent_for, pid):
    child = Child([TIMEOUT, TIMEOUT], pid=pid)
    agent = agent_for(child)
    with pytest.raises(AgentNotEnded, match="invalid process group ID"):
        agent.close()
    assert child.events == ["input", *GRACES]
    assert not agent.ended


@pytest.mark.parametrize("interrupt_storage", [True, False], ids=["lost-handle", "creation-error"])
def test_unrecorded_dispatch_blocks_every_retry(agent_for, monkeypatch, interrupt_storage):
    child = Child([TIMEOUT, TIMEOUT, 0])
    agent = agent_for(child)
    if interrupt_storage:
        install_helper(monkeypatch, child)
        interrupt = interrupt_helper_assignment(monkeypatch, after_store=False)
        with pytest.raises(KeyboardInterrupt) as failure:
            agent.close()
        assert failure.value is interrupt
    else:
        creation_error = OSError("helper creation failed")
        install_helper(monkeypatch, child, launch_error=creation_error)
        with pytest.raises(AgentNotEnded, match="helper creation failed") as failure:
            agent.close()
        assert failure.value.__cause__ is creation_error

    first_attempt = ["input", *GRACES, "helper"]
    assert child.events == first_attempt
    assert not agent.ended
    for _ in range(2):
        with pytest.raises(AgentNotEnded, match="no recorded handle"):
            agent.close()
        assert child.events == first_attempt
        assert not agent.ended


@pytest.mark.parametrize("status", [0, 7])
def test_interrupt_after_storing_helper_retries_its_wait(agent_for, monkeypatch, status):
    child = Child([TIMEOUT, TIMEOUT, 0])
    agent = agent_for(child)
    install_helper(monkeypatch, child, status)
    interrupt = interrupt_helper_assignment(monkeypatch, after_store=True)

    with pytest.raises(KeyboardInterrupt) as interrupted:
        agent.close()
    assert interrupted.value is interrupt
    assert not agent.ended
    first_attempt = ["input", *GRACES, "helper"]
    assert child.events == first_attempt

    settled = [*first_attempt, ("helper-wait", 5)]
    if status == 0:
        agent.close()
        assert child.events == [*settled, FINAL_WAIT, "output"]
    else:
        with pytest.raises(AgentNotEnded, match="helper exited with status 7") as failure:
            agent.close()
        assert child.events == settled
        assert not agent.ended
        failure.value.close()
        assert child.events == [*settled, "input", ("child-wait", 0.2), "output"]
    assert agent.ended


@pytest.mark.parametrize(("outcome", "error"), [
    (TIMEOUT, AgentNotEnded),
    (KeyboardInterrupt(), KeyboardInterrupt),
    (OSError("helper wait failed"), AgentNotEnded),
])
def test_retry_waits_for_held_helper_before_child(agent_for, monkeypatch, outcome, error):
    child = Child([TIMEOUT, TIMEOUT, -9])
    agent = agent_for(child)
    install_helper(monkeypatch, child, outcome, 0)
    with pytest.raises(error) as failure:
        agent.close()
    assert not agent.ended
    first_attempt = ["input", *GRACES, "helper", ("helper-wait", 5)]
    assert child.events == first_attempt
    retry = failure.value.close if isinstance(failure.value, AgentNotEnded) else agent.close
    retry()
    assert agent.ended
    assert child.events == [*first_attempt, ("helper-wait", 5), FINAL_WAIT, "output"]


def test_nonzero_helper_status_reports_failure_and_allows_retry(agent_for, monkeypatch):
    child = Child([TIMEOUT, TIMEOUT, 0])
    agent = agent_for(child)
    install_helper(monkeypatch, child, 7)
    with pytest.raises(AgentNotEnded, match="helper exited with status 7") as failure:
        agent.close()
    assert child.events == ["input", *GRACES, "helper", ("helper-wait", 5)]
    assert not agent.ended
    failure.value.close()
    assert child.events[-3:] == ["input", ("child-wait", 0.2), "output"]


@pytest.mark.parametrize(("outcome", "error"), [(TIMEOUT, AgentNotEnded), (KeyboardInterrupt(), KeyboardInterrupt)])
def test_lingering_launcher_retries_only_final_wait(agent_for, monkeypatch, outcome, error):
    child = Child([TIMEOUT, TIMEOUT, outcome, 0])
    agent = agent_for(child)
    install_helper(monkeypatch, child, 0)
    with pytest.raises(error) as failure:
        agent.close()
    assert not agent.ended
    first_attempt = ["input", *GRACES, "helper", ("helper-wait", 5), FINAL_WAIT]
    assert child.events == first_attempt
    retry = failure.value.close if isinstance(failure.value, AgentNotEnded) else agent.close
    retry()
    assert agent.ended
    assert child.events == [*first_attempt, FINAL_WAIT, "output"]


def test_agents_sharing_ending_have_independent_progress(agent_for, monkeypatch):
    ending = Ending(0.2, 0.3)
    child = Child([TIMEOUT, TIMEOUT, 0])
    first = agent_for(child, ending=ending)
    second_child = Child([0], pid=200)
    second = agent_for(second_child, ending=ending)
    install_helper(monkeypatch, child, TIMEOUT, 0)

    with pytest.raises(AgentNotEnded) as failure:
        first.close()
    second.close()
    assert second_child.events == ["input", ("child-wait", 0.2), "output"]
    assert second.ended and not first.ended
    failure.value.close()
    assert first.ended
    assert child.events == ["input", *GRACES, "helper", ("helper-wait", 5),
                            ("helper-wait", 5), FINAL_WAIT, "output"]


@pytest.mark.parametrize("field", ["input_grace", "term_grace"])
@pytest.mark.parametrize("invalid", [math.nan, math.inf, -math.inf, -1])
def test_graces_must_be_finite_and_nonnegative(field, invalid):
    with pytest.raises(ValueError, match=field):
        Ending(**{field: invalid})


@pytest.mark.parametrize("field", ["input_grace", "term_grace"])
def test_mutated_grace_is_retriable(agent_for, field):
    ending = Ending(0, 0)
    child = Child([TIMEOUT, TIMEOUT, 0])
    agent = agent_for(child, run_as=None, ending=ending)
    setattr(ending, field, math.nan)
    with pytest.raises(AgentNotEnded, match=field) as failure:
        agent.close()
    assert child.events == []
    setattr(ending, field, 0)
    failure.value.close()
    assert child.events == ["input", ("child-wait", 0), "term", ("child-wait", 0),
                            "kill", FINAL_WAIT, "output"]


def test_waits_use_graces_snapshotted_before_input_close(agent_for):
    ending = Ending(0.2, 0.3)
    child = Child([TIMEOUT, -15])
    agent = agent_for(child, ending=ending)

    def close_input():
        ending.input_grace = ending.term_grace = math.nan

    agent.connection.close_input = close_input
    agent.close()
    assert child.events == [*GRACES, "output"]


def test_failed_start_retains_helper_and_chains_start_failure(agent_for, monkeypatch):
    child = Child([TIMEOUT, TIMEOUT, 0])
    install_helper(monkeypatch, child, TIMEOUT, 0)
    startup_failure = RuntimeError("connection construction failed")

    def fail(*args, **kwargs):
        raise startup_failure

    monkeypatch.setattr(session, "Connection", fail)
    with pytest.raises(AgentNotEnded, match="helper timed out") as failure:
        agent_for(child)
    assert failure.value.__cause__ is startup_failure
    assert child.events == ["input", *GRACES, "helper", ("helper-wait", 5)]
    failure.value.close()
    assert child.events[-3:] == [("helper-wait", 5), FINAL_WAIT, "output"]


def test_failed_start_preserves_guard_for_unrecorded_dispatch(agent_for, monkeypatch):
    child = Child([TIMEOUT, TIMEOUT, 0])
    install_helper(monkeypatch, child)
    interrupt_helper_assignment(monkeypatch, after_store=False)
    startup_failure = RuntimeError("connection construction failed")

    def fail(*args, **kwargs):
        raise startup_failure

    monkeypatch.setattr(session, "Connection", fail)
    with pytest.raises(AgentNotEnded, match="interrupted while recording the helper") as failure:
        agent_for(child)
    assert failure.value.__cause__ is startup_failure
    first_attempt = ["input", *GRACES, "helper"]
    assert child.events == first_attempt

    retry = failure.value.close
    for _ in range(2):
        with pytest.raises(AgentNotEnded, match="no recorded handle") as guarded:
            retry()
        assert guarded.value.close == retry
        assert child.events == first_attempt
