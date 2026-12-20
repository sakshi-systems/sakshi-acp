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


@pytest.mark.parametrize("chained", [True, False])
def test_startup_cleanup_reports_outer_error_and_only_its_direct_cause(monkeypatch, chained):
    steps = iter(["flush", "sleep", "retry"])
    reports = []
    timestamps = iter([0, 1])

    class Stdout(StringIO):
        def flush(self):
            assert next(steps) == "flush"
            reports.append(json.loads(self.getvalue()))

    def sleep(seconds):
        assert next(steps) == "sleep"
        assert seconds == 1

    def retry():
        assert next(steps) == "retry"

    def start(agent, *, run_as, agent_env):
        failure = AgentNotEnded("outer cleanup failure", retry)
        if chained:
            raise failure from RuntimeError("startup failed")
        raise failure

    monkeypatch.setattr(sys, "argv", ARGV)
    monkeypatch.setattr(sys, "stdout", Stdout())
    monkeypatch.setattr(smoke.sakshi_acp, "start", start)
    monkeypatch.setattr(smoke, "time", SimpleNamespace(monotonic=lambda: next(timestamps), sleep=sleep))

    assert smoke.main() == 1
    assert next(steps, None) is None
    expected = {
        "agent": "claude",
        "close_error": "AgentNotEnded: outer cleanup failure",
        "process_returncode": None,
        "seconds_to_end": None,
        "seconds": 1,
    }
    if chained:
        expected["setup_error"] = "RuntimeError: startup failed"
    assert reports == [expected]


def test_smoke_retries_with_the_current_owner_and_preserves_the_report(monkeypatch):
    steps = iter(["close", "flush", "sleep", "first callback", "sleep", "next callback"])
    reports = []
    process = SimpleNamespace(returncode=None)
    timestamps = iter([0, 1, 3])

    class Stdout(StringIO):
        def flush(self):
            assert next(steps) == "flush"
            reports.append(json.loads(self.getvalue()))

    def sleep(seconds):
        assert next(steps) == "sleep"
        assert seconds == 1

    def next_callback():
        assert next(steps) == "next callback"
        process.returncode = 0

    def first_callback():
        assert next(steps) == "first callback"
        raise AgentNotEnded("later cleanup failure", next_callback)

    def close():
        assert next(steps) == "close"
        process.returncode = 7
        raise AgentNotEnded("first cleanup failure", first_callback)

    def prompt(text):
        return SimpleNamespace(stop_reason="end_turn", text="done", usage={}, cost=None,
                               quota=None, tool_calls=[])

    session = SimpleNamespace(id="session-id", prompt=prompt)
    agent = SimpleNamespace(info={}, process=process, new_session=lambda *args, **kwargs: session,
                            close=close)
    monkeypatch.setattr(sys, "argv", ARGV)
    monkeypatch.setattr(sys, "stdout", Stdout())
    monkeypatch.setattr(smoke.sakshi_acp, "start", lambda *args, **kwargs: agent)
    monkeypatch.setattr(smoke, "time", SimpleNamespace(monotonic=lambda: next(timestamps), sleep=sleep))

    assert smoke.main() == 1
    assert next(steps, None) is None
    report, = reports
    assert report["stop_reason"] == "end_turn"
    assert report["close_error"] == "AgentNotEnded: first cleanup failure"
    assert report["process_returncode"] == 7
    assert report["seconds_to_end"] == 2
    assert report["seconds"] == 3
    assert process.returncode == 0
