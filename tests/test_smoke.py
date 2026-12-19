"""Verify the smoke verdict with local turn and process observations."""

import json
import sys
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest

from sakshi_acp import Agent, AgentNotEnded, Fault, Given, Session, StartRefused, ToolCall
from sakshi_acp.platforms import ProcessRecord
from scripts import smoke

from pipe_peer import isolated, pipe_peer, request_frame


ORIGINAL = ProcessRecord(pid=42, parent=41, uid=501, started=1_700_000_000_000_000,
                         command_name="agent")


@pytest.fixture
def run_smoke(monkeypatch, capsys):
    def run(*, original=ORIGINAL, observed=None, factory_error=None, read_error=None,
            close_fails=False, stop_reason="end_turn", fault=None, setup_error=None, malformed=None,
            prompt_action=None):
        events = []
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
            process = SimpleNamespace(pid=ORIGINAL.parent)

            @property
            def process_record(self):
                events.append("capture")
                if malformed == "record":
                    raise OSError("capture failed")
                return original

            def new_session(self, cwd, *, model, effort):
                assert (cwd, model, effort) == ("/work", "small", "low")
                if malformed == "id":
                    return SimpleNamespace(prompt=prompt)
                if setup_error is not None:
                    raise setup_error
                return SimpleNamespace(id="session-id", prompt=prompt)

            def close(self):
                nonlocal now
                events.append("close")
                now += 2
                if close_fails:
                    raise AgentNotEnded("close lost its evidence", self.close)

        def read(pid):
            events.append(("read", pid))
            if read_error is not None:
                raise read_error
            return observed

        def process_reader():
            nonlocal now
            events.append("reader")
            now += 5
            if factory_error is not None:
                raise factory_error
            return SimpleNamespace(read=read)

        monkeypatch.setattr(sys, "argv", ["smoke.py", "--agent", "claude", "--cwd", "/work",
                                          "--model", "small", "--effort", "low"])
        monkeypatch.setattr(smoke.sakshi_acp, "start", lambda *args, **kwargs: AgentDouble())
        monkeypatch.setattr(smoke.platforms, "process_reader", process_reader)
        monkeypatch.setattr(smoke, "time", SimpleNamespace(monotonic=lambda: now))

        status = smoke.main()
        report = json.loads(capsys.readouterr().out)

        if malformed == "record":
            original = None
        expected_calls = ["capture", "close"]
        if original is not None:
            expected_calls.append("reader")
            if factory_error is None:
                expected_calls.append(("read", original.pid))
            assert report["process_pid"] == original.pid
            assert report["process_started"] == original.started
        assert events == expected_calls
        assert report["seconds_to_end"] == 2
        turn_seconds = 3 if setup_error is None and malformed not in {"info", "id"} else 0
        observation_seconds = 5 if original is not None else 0
        assert report["seconds"] == turn_seconds + 2 + observation_seconds
        return status, report

    return run


@pytest.mark.parametrize("observed, outcome, expected_status", [
    (None, "absent", 0),
    (replace(ORIGINAL, started=ORIGINAL.started + 10_000), "reused", 0),
    (replace(ORIGINAL, parent=1, uid=502, command_name="renamed"), "survived", 1),
])
def test_smoke_verdict_uses_the_recorded_identity(run_smoke, observed, outcome, expected_status):
    status, report = run_smoke(observed=observed)

    assert status == expected_status
    assert report["process_observation"] == outcome
    if observed is None:
        assert "observed_process_started" not in report
    else:
        assert report["observed_process_started"] == observed.started
    assert report["stop_reason"] == "end_turn"
    assert report["text"] == "done"
    assert report["usage"] == {"tokens": 1}
    assert report["cost"] is None
    assert report["quota"] is False
    assert report["tool_calls"] == []
    assert "close_error" not in report
    assert "observation_error" not in report


@pytest.mark.parametrize("stage", ["factory_error", "read_error"])
def test_smoke_fails_when_observation_raises(run_smoke, stage):
    status, report = run_smoke(**{stage: OSError("cannot observe process")})

    assert status == 1
    assert report["process_observation"] == "error"
    assert report["observation_error"] == "OSError: cannot observe process"
    assert "observed_process_started" not in report
    assert "close_error" not in report


def test_smoke_fails_when_close_raises_even_if_process_is_absent(run_smoke):
    status, report = run_smoke(close_fails=True)

    assert status == 1
    assert report["process_observation"] == "absent"
    assert report["close_error"] == "AgentNotEnded: close lost its evidence"
    assert "observation_error" not in report


def test_smoke_reports_session_refusal_and_failed_close_with_a_surviving_agent(run_smoke):
    refusal = StartRefused("session/new", {"message": "session unavailable"})
    status, report = run_smoke(setup_error=refusal, close_fails=True, observed=ORIGINAL)

    assert status == 1
    assert report["setup_error"] == "StartRefused: session/new refused: session unavailable"
    assert report["close_error"] == "AgentNotEnded: close lost its evidence"
    assert report["process_observation"] == "survived"
    assert report["observed_process_started"] == ORIGINAL.started
    assert "stop_reason" not in report


def test_smoke_fails_without_an_original_record(run_smoke):
    status, report = run_smoke(original=None)

    assert status == 1
    assert report["process_observation"] == "missing_record"
    assert "process_pid" not in report
    assert "process_started" not in report


def test_smoke_fails_when_turn_stops_without_end_turn(run_smoke):
    status, report = run_smoke(stop_reason="max_turn_requests")

    assert status == 1
    assert report["stop_reason"] == "max_turn_requests"
    assert report["process_observation"] == "absent"


def test_smoke_preserves_a_turn_fault_alongside_disappearance(run_smoke):
    error = {"message": "unavailable"}
    fault = Fault("transient", error, [ToolCall("1", "read", "read", status="failed")])
    status, report = run_smoke(fault=fault)

    assert status == 1
    assert report["fault"] == "transient"
    assert report["error"] == error
    assert report["tool_calls"] == [["read", "read", "failed"]]
    assert report["process_observation"] == "absent"


@pytest.mark.parametrize("malformed, field", [
    ("info", "setup_error"), ("id", "setup_error"),
    ("result", "turn_error"),
])
def test_malformed_response_keeps_all_diagnostics(run_smoke, malformed, field):
    status, report = run_smoke(malformed=malformed, close_fails=True, read_error=OSError("lookup failed"))

    assert status == 1
    assert report[field].startswith("AttributeError:")
    assert ("setup_error" in report) != ("turn_error" in report)
    assert report["close_error"] == "AgentNotEnded: close lost its evidence"
    assert report["process_observation"] == "error"
    assert report["observation_error"] == "OSError: lookup failed"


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
        status, report = run_smoke(prompt_action=session.prompt, close_fails=True,
                                   read_error=OSError("lookup failed"))
        responder.result()

    assert status == 1
    assert report["fault"] == "other"
    assert "stopReason" in report["error"]["message"]
    assert report["tool_calls"] == [["Write", "edit", "completed"]]
    assert "turn_error" not in report
    assert report["close_error"] == "AgentNotEnded: close lost its evidence"
    assert report["process_observation"] == "error"
    assert report["observation_error"] == "OSError: lookup failed"


def test_unexpected_prompt_error_fails_even_after_proven_exit(run_smoke):
    status, report = run_smoke(fault=RuntimeError("unexpected reply"))

    assert status == 1
    assert report["turn_error"] == "RuntimeError: unexpected reply"
    assert report["process_observation"] == "absent"


def test_failed_identity_capture_still_closes_agent(run_smoke):
    status, report = run_smoke(malformed="record", close_fails=True)

    assert status == 1
    assert report["close_error"] == "AgentNotEnded: close lost its evidence"
    assert report["process_observation"] == "error"
    assert report["observation_error"] == "OSError: capture failed"
