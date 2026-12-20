"""Verify the smoke verdict with local turn and child exit doubles."""

import json
import sys
import threading
from collections import deque
from io import StringIO
from types import SimpleNamespace

import pytest

from sakshi_acp import Agent, AgentNotEnded, Fault, Given, Session, StartRefused, ToolCall
from scripts import smoke

from pipe_peer import isolated, pipe_peer, request_frame

ARGV = ["smoke.py", "--agent", "claude", "--cwd", "/work", "--model", "small", "--effort", "low"]
FAILED_CLOSE = ("close lost its evidence", None)


@pytest.fixture
def run_smoke(monkeypatch, capsys):
    def run(*, returncode=0, close_outcomes=(None,), stop_reason="end_turn", fault=None,
            setup_error=None, malformed=None,
            prompt_action=None, extra_args=(), expected_agent_env=None):
        remaining_closes = deque(close_outcomes)
        started_environments = []
        now = 0

        def prompt(text):
            nonlocal now
            now += 3
            if prompt_action is not None:
                return prompt_action(text)
            if malformed == "result":
                return SimpleNamespace(stop_reason="end_turn", text=None)
            if fault is not None:
                raise fault
            return SimpleNamespace(stop_reason=stop_reason, text=" done ", usage={"tokens": 1},
                                   cost=None, quota=None, tool_calls=[])

        class AgentDouble:
            info = None if malformed == "info" else {"agentInfo": {"name": "test agent"}}
            process = SimpleNamespace(returncode=None)

            def new_session(self, cwd, *, model, effort):
                assert (cwd, model, effort) == ("/work", "small", "low")
                if malformed == "id":
                    return SimpleNamespace(prompt=prompt)
                if setup_error is not None:
                    raise setup_error
                return SimpleNamespace(id="session-id", prompt=prompt)

            def close(self):
                nonlocal now
                assert remaining_closes, "unexpected close"
                if len(remaining_closes) == len(close_outcomes):
                    now += 2
                    self.process.returncode = returncode
                diagnostic = remaining_closes.popleft()
                if diagnostic is not None:
                    raise AgentNotEnded(diagnostic, self.close)

        def start(agent, *, run_as, agent_env):
            started_environments.append(agent_env)
            return AgentDouble()

        monkeypatch.setattr(sys, "argv", [*ARGV, *extra_args])
        monkeypatch.setattr(smoke.sakshi_acp, "start", start)
        monkeypatch.setattr(smoke, "time", SimpleNamespace(monotonic=lambda: now, sleep=lambda _: None))

        status = smoke.main()
        report = json.loads(capsys.readouterr().out)

        assert started_environments == [expected_agent_env]
        assert not remaining_closes
        assert report["process_returncode"] == returncode
        assert report["seconds_to_end"] == 2
        turn_seconds = 3 if setup_error is None and malformed not in {"info", "id"} else 0
        assert report["seconds"] == turn_seconds + 2
        return status, report

    return run


@pytest.mark.parametrize(("extra_args", "agent_env"), [
    ((), None),
    (("--env", "FIRST=value", "--env", "SECOND=value=with=equals"),
     {"FIRST": "value", "SECOND": "value=with=equals"}),
])
def test_smoke_forwards_the_parsed_environment(run_smoke, extra_args, agent_env):
    run_smoke(extra_args=extra_args, expected_agent_env=agent_env)


@pytest.mark.parametrize(("returncode", "expected_status"), [(None, 1), (0, 0), (7, 0), (-9, 0)])
def test_smoke_verdict_uses_the_stored_return_code(run_smoke, returncode, expected_status):
    status, report = run_smoke(returncode=returncode)

    assert status == expected_status
    assert report["stop_reason"] == "end_turn"
    assert report["text"] == "done"
    assert report["usage"] == {"tokens": 1}
    assert report["cost"] is None
    assert report["quota"] is False
    assert report["tool_calls"] == []
    assert "close_error" not in report


def test_smoke_fails_when_close_raises_even_with_a_return_code(run_smoke):
    status, report = run_smoke(close_outcomes=FAILED_CLOSE)

    assert status == 1
    assert report["close_error"] == "AgentNotEnded: close lost its evidence"


def test_smoke_reports_session_refusal_and_failed_close_without_a_return_code(run_smoke):
    refusal = StartRefused("session/new", {"message": "session unavailable"})
    status, report = run_smoke(setup_error=refusal, close_outcomes=FAILED_CLOSE, returncode=None)

    assert status == 1
    assert report["setup_error"] == "StartRefused: session/new refused: session unavailable"
    assert report["close_error"] == "AgentNotEnded: close lost its evidence"
    assert "stop_reason" not in report


def test_smoke_fails_when_turn_stops_without_end_turn(run_smoke):
    status, report = run_smoke(stop_reason="max_turn_requests")

    assert status == 1
    assert report["stop_reason"] == "max_turn_requests"


def test_smoke_preserves_a_turn_fault_alongside_child_exit(run_smoke):
    error = {"message": "unavailable"}
    fault = Fault("transient", error, [ToolCall("1", "read", "read", status="failed")])
    status, report = run_smoke(fault=fault)

    assert status == 1
    assert report["fault"] == "transient"
    assert report["error"] == error
    assert report["tool_calls"] == [["read", "read", "failed"]]


@pytest.mark.parametrize("malformed, field", [
    ("info", "setup_error"), ("id", "setup_error"),
    ("result", "turn_error"),
])
def test_malformed_response_keeps_all_diagnostics(run_smoke, malformed, field):
    status, report = run_smoke(malformed=malformed, close_outcomes=FAILED_CLOSE, returncode=None)

    assert status == 1
    assert report[field].startswith("AttributeError:")
    assert ("setup_error" in report) != ("turn_error" in report)
    assert report["close_error"] == "AgentNotEnded: close lost its evidence"


@isolated
def test_smoke_reports_null_wire_result_with_tool_evidence(run_smoke):
    agent = Agent.__new__(Agent)
    agent._sessions = {}
    agent._sessions_lock = threading.Lock()
    agent.quota = None
    with pipe_peer(agent._on_request, agent._on_notification) as peer:
        agent.connection = peer.connection
        session = Session(agent, "session-id", Given(), None)
        agent._sessions[session.id] = session

        def reply_to_prompt():
            frame = peer.frame()
            assert frame == request_frame(frame["id"], "session/prompt", {
                "sessionId": session.id, "prompt": [{"type": "text", "text": smoke.PROMPT}],
            })
            peer.send(method="session/update", params={"sessionId": session.id, "update": {
                "sessionUpdate": "tool_call", "toolCallId": "call-1", "name": "Write", "kind": "edit",
                "status": "completed",
            }})
            peer.send(id=frame["id"], result=None)

        def scripted_peer():
            try:
                reply_to_prompt()
            except BaseException:
                peer.connection.close_input()
                raise

        responder = peer.run(scripted_peer)
        status, report = run_smoke(prompt_action=session.prompt, close_outcomes=FAILED_CLOSE, returncode=None)
        responder.result()

    assert status == 1
    assert report["fault"] == "other"
    assert "stopReason" in report["error"]["message"]
    assert report["tool_calls"] == [["Write", "edit", "completed"]]
    assert "turn_error" not in report
    assert report["close_error"] == "AgentNotEnded: close lost its evidence"


def test_unexpected_prompt_error_fails_even_after_proven_exit(run_smoke):
    status, report = run_smoke(fault=RuntimeError("unexpected reply"))

    assert status == 1
    assert report["turn_error"] == "RuntimeError: unexpected reply"


@pytest.fixture
def smoke_script(monkeypatch):
    def install(steps, *, sleep_interrupt=False, output_error=None, timing_interrupt=None,
                at_call_boundary=False):
        remaining = deque(steps)
        reports = []
        buffer = StringIO()
        now = 0.0
        pauses = []

        def step(name, seconds=0):
            nonlocal now
            assert remaining, f"unexpected {name}"
            assert remaining.popleft() == name
            now += seconds

        class Stdout:
            def write(self, value):
                if output_error == "write":
                    step("write error")
                    raise OSError("write failed")
                return buffer.write(value)

            def flush(self):
                step("flush")
                if output_error == "flush":
                    raise OSError("flush failed")
                reports.append(json.loads(buffer.getvalue()))

        def sleep(seconds):
            step("sleep", seconds)
            assert seconds > 0
            pauses.append(seconds)
            assert seconds == pauses[0]
            if sleep_interrupt and len(pauses) == 1:
                raise KeyboardInterrupt("during pause")

        def interrupt_timing():
            if timing_interrupt is not None and remaining and remaining[0] == "interrupt close timing":
                step("interrupt close timing")
                raise timing_interrupt

        def monotonic():
            if not at_call_boundary:
                interrupt_timing()
            return now

        def interrupt_timestamp_call(frame, event, _arg):
            # A call event fires before the timestamp function enters its own handler.
            if event != "call" or frame.f_back.f_code is not smoke.main.__code__:
                return
            if (frame.f_code is monotonic.__code__
                    or frame.f_code.co_filename == smoke.main.__code__.co_filename):
                interrupt_timing()

        def run(start_action):
            def start(agent, *, run_as, agent_env):
                step("start", 1)
                return start_action()

            monkeypatch.setattr(sys, "argv", ARGV)
            monkeypatch.setattr(sys, "stdout", Stdout())
            monkeypatch.setattr(smoke.sakshi_acp, "start", start)
            monkeypatch.setattr(smoke, "time", SimpleNamespace(monotonic=monotonic, sleep=sleep))
            previous_profile = sys.getprofile()
            if at_call_boundary:
                sys.setprofile(interrupt_timestamp_call)
            try:
                return smoke.main()
            finally:
                if at_call_boundary:
                    sys.setprofile(previous_profile)

        return SimpleNamespace(run=run, step=step, reports=reports, remaining=remaining)

    return install


def agent_double(close, *, returncode=None, prompt_action=None):
    def prompt(text):
        if prompt_action is not None:
            return prompt_action(text)
        return SimpleNamespace(stop_reason="end_turn", text="done", usage={}, cost=None,
                               quota=None, tool_calls=[])

    return SimpleNamespace(
        info={"agentInfo": {"name": "test agent"}},
        process=SimpleNamespace(returncode=returncode),
        new_session=lambda *args, **kwargs: SimpleNamespace(id="session-id", prompt=prompt),
        close=close,
    )


@pytest.mark.parametrize("chained", [True, False])
def test_startup_cleanup_reports_outer_error_and_only_its_direct_cause(smoke_script, chained):
    script = smoke_script(["start", "flush", "sleep", "startup retry"])

    def retry():
        script.step("startup retry")
        expected = {
            "agent": "claude",
            "close_error": "AgentNotEnded: outer cleanup failure",
            "process_returncode": None,
            "seconds_to_end": None,
            "seconds": 1,
        }
        if chained:
            expected["setup_error"] = "RuntimeError: startup failed"
        assert script.reports == [expected]

    def start():
        failure = AgentNotEnded("outer cleanup failure", retry)
        if chained:
            raise failure from RuntimeError("startup failed")
        raise failure

    assert script.run(start) == 1
    assert not script.remaining


@pytest.mark.parametrize("error", [RuntimeError("startup failed"), KeyboardInterrupt("startup interrupted")])
def test_smoke_reports_startup_without_an_agent(smoke_script, error):
    script = smoke_script(["start", "flush"])

    def start():
        raise error

    if isinstance(error, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt) as caught:
            script.run(start)
        assert caught.value is error
    else:
        assert script.run(start) == 1
    assert script.reports == [{
        "agent": "claude",
        "setup_error": f"{type(error).__name__}: {error}",
        "process_returncode": None,
        "seconds_to_end": None,
        "seconds": 1,
    }]
    assert not script.remaining


@pytest.mark.parametrize("interrupt_close", [True, False])
def test_smoke_retries_with_the_current_owner_and_preserves_the_report(smoke_script, interrupt_close):
    first_retry = "agent retry" if interrupt_close else "first callback"
    script = smoke_script([
        "start", "initial close", "flush", "sleep", "sleep", first_retry,
        "sleep", "next callback", "sleep", "next callback",
    ], sleep_interrupt=True)
    next_attempts = deque([KeyboardInterrupt("during callback"), None])

    def next_callback():
        script.step("next callback", 5)
        assert len(script.reports) == 1
        agent.process.returncode = 0
        outcome = next_attempts.popleft()
        if outcome is not None:
            raise outcome

    def retry():
        script.step(first_retry, 5)
        raise AgentNotEnded("later cleanup failure", next_callback)

    close_attempts = deque(["initial close", "agent retry"] if interrupt_close else ["initial close"])

    def close():
        assert close_attempts, "unexpected agent close"
        if close_attempts.popleft() == "agent retry":
            retry()
        script.step("initial close", 2)
        agent.process.returncode = 7
        if interrupt_close:
            raise KeyboardInterrupt("initial close interrupted")
        raise AgentNotEnded("first cleanup failure", retry)

    agent = agent_double(close)
    assert script.run(lambda: agent) == 1
    assert not script.remaining
    assert not next_attempts
    report, = script.reports
    assert report["stop_reason"] == "end_turn"
    assert report["close_error"] == (
        "KeyboardInterrupt: initial close interrupted" if interrupt_close
        else "AgentNotEnded: first cleanup failure"
    )
    assert report["process_returncode"] == 7
    assert report["seconds_to_end"] == 2
    assert report["seconds"] == 3
    assert agent.process.returncode == 0


@pytest.mark.parametrize("output_error, output_step", [("write", "write error"), ("flush", "flush")])
def test_smoke_cleans_up_before_propagating_output_errors(smoke_script, output_error, output_step):
    script = smoke_script(["start", "initial close", output_step, "sleep", "retry"],
                          output_error=output_error)

    def retry():
        script.step("retry")

    def close():
        script.step("initial close")
        raise AgentNotEnded("close failed", retry)

    with pytest.raises(OSError, match=f"{output_error} failed"):
        script.run(lambda: agent_double(close))
    assert not script.remaining


@pytest.mark.parametrize("at_call_boundary", [False, True])
@pytest.mark.parametrize(("timing_steps", "total"), [
    (["interrupt close timing", "initial close"], 3),
    (["initial close", "interrupt close timing"], None),
])
def test_smoke_reports_and_cleans_up_when_close_timing_is_interrupted(
    smoke_script, timing_steps, total, at_call_boundary,
):
    interrupt = KeyboardInterrupt("close timing interrupted")
    script = smoke_script(
        ["start", *timing_steps, "flush", "sleep", "retry"],
        timing_interrupt=interrupt,
        at_call_boundary=at_call_boundary,
    )

    def retry():
        script.step("retry")
        report, = script.reports
        assert report["close_error"] == "AgentNotEnded: close failed"
        assert report["process_returncode"] == 7
        assert report["seconds_to_end"] is None
        assert report["seconds"] == total
        assert report["timing_error"] == "KeyboardInterrupt: close timing interrupted"

    def close():
        script.step("initial close", 2)
        raise AgentNotEnded("close failed", retry)

    with pytest.raises(KeyboardInterrupt) as caught:
        script.run(lambda: agent_double(close, returncode=7))
    assert caught.value is interrupt
    assert not script.remaining


def test_smoke_reports_and_cleans_up_before_propagating_a_prompt_interrupt(smoke_script):
    script = smoke_script(["start", "prompt", "initial close", "flush", "sleep", "retry"])
    interrupt = KeyboardInterrupt("prompt interrupted")

    def prompt_action(text):
        script.step("prompt", 3)
        raise interrupt

    def retry():
        script.step("retry")
        report, = script.reports
        assert report["turn_error"] == "KeyboardInterrupt: prompt interrupted"
        assert report["close_error"] == "AgentNotEnded: close failed"
        assert report["session"] == "session-id"
        assert report["process_returncode"] is None
        assert report["seconds_to_end"] == 2
        assert report["seconds"] == 6

    def close():
        script.step("initial close", 2)
        raise AgentNotEnded("close failed", retry)

    with pytest.raises(KeyboardInterrupt) as caught:
        script.run(lambda: agent_double(close, prompt_action=prompt_action))
    assert caught.value is interrupt
    assert not script.remaining
