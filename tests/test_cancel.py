"""Prompt ownership and cancellation over an agent connection with local pipes."""

from contextlib import contextmanager
import threading

import pytest

import sakshi_acp
from sakshi_acp import Agent, CancelNotSent, Fault, Given, SakshiAcpError, Session, StartRefused, rpc
from sakshi_acp.session import _Turn

from pipe_peer import PROGRESS, WAIT, isolated, pipe_peer, request_frame

RPC_ERROR = {"code": -32000, "message": "prompt failed", "data": {"detail": "peer"}}
TOOL = {"sessionUpdate": "tool_call", "toolCallId": "call-1", "name": "Read",
        "kind": "read", "title": "Read notes", "status": "in_progress"}
TOOL_FIELDS = ("call-1", "Read", "read", "Read notes", "in_progress")


@contextmanager
def agent_peer(monkeypatch, profile="codex"):
    agent = Agent.__new__(Agent)
    agent.profile = sakshi_acp.AGENTS[profile]
    agent.quota = None
    agent._sessions = {}
    agent._sessions_lock = threading.Lock()
    closes, waits, reader_errors = [], [], []
    marker = threading.Event()
    read = rpc.Connection._read
    init_turn = _Turn.__init__

    def record_reader(connection):
        try:
            read(connection)
        except Exception as exc:
            reader_errors.append(exc)

    def guard_turn(turn, *args, **kwargs):
        init_turn(turn, *args, **kwargs)
        if hasattr(turn, "done"):
            def record_wait(*args, **kwargs):
                waits.append((args, kwargs))
                return turn.done.is_set()

            turn.done.wait = record_wait

    def on_notification(method, params):
        if method == "peer/marker":
            marker.set()
        else:
            agent._on_notification(method, params)

    monkeypatch.setattr(rpc.Connection, "_read", record_reader)
    monkeypatch.setattr(_Turn, "__init__", guard_turn)
    monkeypatch.setattr(agent, "close", lambda: closes.append(threading.current_thread()))
    with pipe_peer(agent._on_request, on_notification) as peer:
        agent.connection = peer.connection
        agent.process = peer.connection.process
        try:
            yield peer, agent, marker, waits, closes, reader_errors
        finally:
            # Closing input releases a reader blocked in its own synchronous request.
            peer.run(peer.connection.close_input).result()


def handle(agent, session_id="main", callback=None, given=Given()):
    session = Session(agent, session_id, given, callback)
    with agent._sessions_lock:
        agent._sessions[session_id] = session
    return session


def sent_prompt(peer, session, text):
    worker = peer.run(lambda: session.prompt(text))
    frame = peer.frame()
    assert_prompt(frame, session, text)
    return worker, frame["id"]


def assert_prompt(frame, session, text):
    assert frame == request_frame(frame["id"], "session/prompt", {
        "sessionId": session.id, "prompt": [{"type": "text", "text": text}],
    })


def reply(peer, request_id, reason="end_turn"):
    peer.send(id=request_id, result={"stopReason": reason})


def update(peer, session, body):
    peer.send(method="session/update", params={"sessionId": session.id, "update": body})


def chunk(text):
    return {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}


def checkpoint(peer, marker, timeout=WAIT):
    marker.clear()
    peer.send(method="peer/marker")
    return marker.wait(timeout)


def outcome(worker):
    finished = worker.done.wait(PROGRESS)
    return finished, worker.value, worker.error


def call_fields(result):
    return [(call.id, call.name, call.kind, call.title, call.status) for call in result.tool_calls]


def fence(peer):
    worker = peer.run(lambda: peer.connection.notify("client/fence", {}))
    frames = []
    while (frame := peer.frame()) != {"jsonrpc": "2.0", "method": "client/fence", "params": {}}:
        frames.append(frame)
    worker.result()
    return frames


def setup_session(peer, agent, operation, session_id, **kwargs):
    def start():
        if operation == "load":
            return agent.load_session(session_id, "/work", model="provider:model", effort="low", **kwargs)
        return agent.new_session("/work", model="provider:model", effort="low", **kwargs)

    return peer.run(start)


def setup_request(peer, method, **params):
    frame = peer.frame()
    assert frame == request_frame(frame["id"], method, params)
    return frame["id"]


def finish_settings(peer, session_id):
    for option, value in (("model", "provider:model"), ("reasoning_effort", "low")):
        request_id = setup_request(peer, "session/set_config_option", sessionId=session_id,
                                   configId=option, value=value)
        peer.send(id=request_id, result=None)


def ask_about_edit(peer, session_id, decision):
    peer.send(id="edit-permission", method="session/request_permission", params={
        "sessionId": session_id, "toolCall": {"kind": "edit"},
        "options": [{"kind": "allow_once", "optionId": "allow"},
                    {"kind": "reject_once", "optionId": "reject"}],
    })
    assert peer.frame() == {"jsonrpc": "2.0", "id": "edit-permission",
                            "result": {"outcome": {"outcome": "selected", "optionId": decision}}}


@pytest.mark.parametrize("operation", ["load", "new"])
@isolated
def test_first_registration_owns_replay_and_configuration(monkeypatch, operation):
    class CustomSessionId(str):
        def __hash__(self):
            return int(hash(str.__str__(self)) == 0)

        def __str__(self):
            return "different text"

    owner_updates, contender_updates, sibling_updates = [], [], []
    session_id = " session "
    with agent_peer(monkeypatch, "hermes") as (peer, agent, marker, _, _, _):
        sibling = handle(agent, "session", callback=sibling_updates.append)
        first = setup_session(peer, agent, operation, CustomSessionId(session_id), given=Given(denied_tools=("edit",)),
                              on_update=owner_updates.append)
        params = {"cwd": "/work", "mcpServers": []}
        if operation == "load":
            params["sessionId"] = session_id
        initial_request = setup_request(peer, f"session/{operation}", **params)
        if operation == "new":
            peer.send(id=initial_request, result={"sessionId": session_id})
            mode_request = setup_request(peer, "session/set_mode", sessionId=session_id, modeId="default")

        # Keep the first request pending until the collision and routing checks finish.
        # The peer closes input during teardown, releasing either pending setup on failure.
        contender = setup_session(peer, agent, operation, session_id, on_update=contender_updates.append)
        if operation == "new":
            new_request = setup_request(peer, "session/new", cwd="/work", mcpServers=[])
            peer.send(id=new_request, result={"sessionId": session_id})
        with pytest.raises(StartRefused) as refused:
            contender.result()
        assert refused.value.step == f"session/{operation}"
        assert fence(peer) == []

        if operation == "load":
            peer.send(method="session/update", params={"sessionId": session_id, "update": chunk("replay")})
            ask_about_edit(peer, session_id, "reject")
            peer.send(id=initial_request, result=None)
            mode_request = setup_request(peer, "session/set_mode", sessionId=session_id, modeId="default")

        for invalid_id in ({}, {"sessionId": "unknown"}, {"sessionId": []}, {"sessionId": ""}):
            peer.send(method="session/update", params={**invalid_id, "update": chunk("unowned")})
        peer.send(method="session/update", params=["invalid"])
        peer.send(id="malformed-permission", method="session/request_permission", params=["invalid"])
        assert peer.frame() == {"jsonrpc": "2.0", "id": "malformed-permission",
                                "result": {"outcome": {"outcome": "cancelled"}}}
        peer.send(method="session/update", params={"sessionId": session_id, "update": chunk("configuring")})
        update(peer, sibling, chunk("sibling"))
        assert checkpoint(peer, marker)
        ask_about_edit(peer, session_id, "reject")
        ask_about_edit(peer, sibling.id, "allow")
        peer.send(id=mode_request, result=None)
        finish_settings(peer, session_id)
        registered_id = first.result().id
        assert type(registered_id) is str and registered_id == session_id

    expected = [chunk("replay")] if operation == "load" else []
    assert owner_updates == [*expected, chunk("configuring")]
    assert contender_updates == []
    assert sibling_updates == [chunk("sibling")]


@pytest.mark.parametrize("result", [None, [], {}, {"sessionId": ""}, {"sessionId": 1}, {"sessionId": []}])
@isolated
def test_malformed_new_result_registers_nothing(monkeypatch, result):
    with agent_peer(monkeypatch, "hermes") as (peer, agent, _, _, _, _):
        worker = setup_session(peer, agent, "new", None)
        new_request = setup_request(peer, "session/new", cwd="/work", mcpServers=[])
        peer.send(id=new_request, result=result)
        with pytest.raises(StartRefused) as refused:
            worker.result()
        assert refused.value.step == "session/new"
        assert fence(peer) == []
        assert agent._sessions == {}


@pytest.mark.parametrize("session_id", ["", None, 1, []])
@isolated
def test_invalid_load_id_sends_nothing(monkeypatch, session_id):
    with agent_peer(monkeypatch, "hermes") as (peer, agent, _, _, _, _):
        worker = setup_session(peer, agent, "load", session_id)
        with pytest.raises(StartRefused) as refused:
            worker.result()
        assert refused.value.step == "session/load"
        assert fence(peer) == []
        assert agent._sessions == {}


@pytest.mark.parametrize("operation, stage", [("load", "request"), ("load", "configuration"),
                                             ("new", "configuration")])
@isolated
def test_failed_setup_releases_only_its_registration(monkeypatch, operation, stage):
    failed_updates, recovered_updates, sibling_updates = [], [], []
    session_id = "recoverable"
    with agent_peer(monkeypatch, "hermes") as (peer, agent, marker, _, _, _):
        sibling = handle(agent, "sibling", callback=sibling_updates.append, given=Given(denied_tools=("edit",)))
        failed = setup_session(peer, agent, operation, session_id, on_update=failed_updates.append)
        params = {"cwd": "/work", "mcpServers": []}
        if operation == "load":
            params["sessionId"] = session_id
        request_id = setup_request(peer, f"session/{operation}", **params)
        if stage == "configuration":
            peer.send(id=request_id, result={"sessionId": session_id} if operation == "new" else None)
            request_id = setup_request(peer, "session/set_mode", sessionId=session_id, modeId="dont_ask")
        peer.send(id=request_id, error=RPC_ERROR)
        with pytest.raises(Fault if stage == "request" else StartRefused) as refused:
            failed.result()
        assert refused.value.error == RPC_ERROR

        peer.send(method="session/update", params={"sessionId": session_id, "update": chunk("failed")})
        update(peer, sibling, chunk("before retry"))
        assert checkpoint(peer, marker)
        assert failed_updates == []
        recovered = setup_session(peer, agent, "load", session_id, on_update=recovered_updates.append)
        load_request = setup_request(peer, "session/load", sessionId=session_id, cwd="/work", mcpServers=[])
        peer.send(method="session/update", params={"sessionId": session_id, "update": chunk("recovered")})
        ask_about_edit(peer, session_id, "allow")
        ask_about_edit(peer, sibling.id, "reject")
        peer.send(id=load_request, result=None)
        mode_request = setup_request(peer, "session/set_mode", sessionId=session_id, modeId="dont_ask")
        peer.send(id=mode_request, result=None)
        finish_settings(peer, session_id)
        assert recovered.result().id == session_id

    assert failed_updates == []
    assert recovered_updates == [chunk("recovered")]
    assert sibling_updates == [chunk("before retry")]


@isolated
def test_prompt_ownership_across_handles(monkeypatch):
    initiating_updates, registered_updates = [], []
    with agent_peer(monkeypatch) as (peer, agent, _, _, _, _):
        original = handle(agent, callback=initiating_updates.append, given=Given(allowed_tools=("read",)))
        registered = handle(agent, callback=registered_updates.append, given=Given(denied_tools=("read",)))
        sibling = handle(agent, "sibling")
        prompt, request_id = sent_prompt(peer, original, "original")

        wrong_cancel = outcome(peer.run(registered.cancel))
        wrong_cancel_wire = fence(peer)
        competing = peer.run(lambda: registered.prompt("competing"))
        rejected, _, rejection = outcome(competing)
        competing_wire = peer.available_bytes()

        text = chunk("original answer")
        update(peer, original, text)
        update(peer, original, TOOL)
        peer.send(id="permission", method="session/request_permission", params={
            "sessionId": original.id, "toolCall": TOOL,
            "options": [{"kind": "allow_once", "optionId": "allow"},
                        {"kind": "reject_once", "optionId": "reject"}],
        })
        permission = peer.frame()
        other, other_id = sent_prompt(peer, sibling, "independent")
        reply(peer, other_id)
        sibling_reason = other.result().stop_reason
        original_pending = not prompt.done.is_set()
        reply(peer, request_id)
        result = prompt.result()

    assert {
        "wrong-handle cancel": wrong_cancel, "cancel bytes": wrong_cancel_wire,
        "competing prompt refused": rejected and isinstance(rejection, SakshiAcpError)
        and not isinstance(rejection, Fault),
        "competing bytes": competing_wire, "initiating updates": initiating_updates,
        "registered updates": registered_updates, "turn evidence": (result.text, call_fields(result)),
        "permission reply": permission,
    } == {
        "wrong-handle cancel": (True, None, None), "cancel bytes": [],
        "competing prompt refused": True, "competing bytes": b"",
        "initiating updates": [text, TOOL], "registered updates": [],
        "turn evidence": ("original answer", [TOOL_FIELDS]),
        "permission reply": {"jsonrpc": "2.0", "id": "permission",
                             "result": {"outcome": {"outcome": "selected", "optionId": "allow"}}},
    }
    assert original_pending and sibling_reason == "end_turn"


@contextmanager
def hold_prompt_completion(monkeypatch, peer, session):
    waiting, release = threading.Event(), threading.Event()
    make_pending = rpc._Pending

    def gated_pending(*args, **kwargs):
        pending = make_pending(*args, **kwargs)
        wait = pending.done.wait

        def hold(*args, **kwargs):
            ready = wait(*args, **kwargs)
            if ready:
                waiting.set()
                assert release.wait(3 * WAIT), "prompt caller gate was never released"
            return ready

        monkeypatch.setattr(pending.done, "wait", hold)
        return pending

    try:
        with monkeypatch.context() as patch:
            patch.setattr(rpc, "_Pending", gated_pending)
            worker, request_id = sent_prompt(peer, session, "predecessor")
        yield worker, request_id, waiting, release
    finally:
        release.set()


@pytest.mark.parametrize("response", [{"result": {"stopReason": "original"}}, {"error": RPC_ERROR}],
                         ids=["reply", "rpc-error"])
@isolated
def test_reader_retires_prompt_before_caller_resumes(monkeypatch, response):
    updates = []
    with agent_peer(monkeypatch) as (peer, agent, marker, waits, closes, _):
        session = handle(agent, callback=updates.append)
        with hold_prompt_completion(monkeypatch, peer, session) as (original, request_id, waiting, release):
            peer.send(id=request_id, **response)
            assert waiting.wait(WAIT), "reply did not reach the prompting caller's gate"
            assert checkpoint(peer, marker), "reader did not finish accepting the reply"
            cancel = outcome(peer.run(session.cancel))
            cancel_wire = fence(peer)

            successor = peer.run(lambda: session.prompt("successor"))
            finished_while_held, _, successor_error = outcome(successor)
            if not finished_while_held:
                frame = peer.frame()
                assert_prompt(frame, session, "successor")
            release.set()
            predecessor_result = outcome(original)

            if not finished_while_held:
                probe = outcome(peer.run(lambda: session.prompt("competing")))
                trailing = fence(peer)
                assert not successor.done.is_set(), "successor completed before its reply"
                assert trailing == [], f"unexpected frames while the successor was pending: {trailing!r}"
                text = chunk("successor answer")
                update(peer, session, text)
                reply(peer, frame["id"], "successor")
                result = successor.result()
                assert probe[0] and isinstance(probe[2], SakshiAcpError) and not isinstance(probe[2], Fault)
                assert (updates, result.text, result.stop_reason) == ([text], "successor answer", "successor")

    finished, value, error = predecessor_result
    assert finished
    if "error" in response:
        assert isinstance(error, Fault) and error.error == RPC_ERROR
    else:
        assert error is None and value.stop_reason == "original"
    assert {
        "cancel": cancel, "wire": cancel_wire, "grace waits": waits, "close attempts": len(closes),
        "successor finished while predecessor held": finished_while_held, "successor error": successor_error,
    } == {
        "cancel": (True, None, None), "wire": [cancel_frame(session)], "grace waits": [], "close attempts": 0,
        "successor finished while predecessor held": False, "successor error": None,
    }


@isolated
def test_terminal_close_retires_prompt_before_caller_resumes(monkeypatch):
    with agent_peer(monkeypatch) as (peer, agent, _, waits, closes, _):
        session = handle(agent)
        with hold_prompt_completion(monkeypatch, peer, session) as (original, _, waiting, release):
            peer.run(peer.connection.close_input).result()
            assert waiting.wait(WAIT), "close did not wake the prompting caller"
            cancel = outcome(peer.run(session.cancel))
            release.set()
            finished, _, error = outcome(original)
            closed_prompt = outcome(peer.run(lambda: session.prompt("after terminal close")))
            wire = peer.drain_to_eof()

    assert finished and isinstance(error, Fault)
    assert closed_prompt[0] and isinstance(closed_prompt[2], Fault)
    assert cancel[:2] == (True, None) and isinstance(cancel[2], CancelNotSent)
    assert (wire, waits, closes) == (b"", [], [])


@pytest.mark.parametrize("ending", ["cancelled", "end_turn", "rpc-error", "ignored"])
@isolated
def test_update_callback_cancels_without_waiting_for_prompt_reply(monkeypatch, ending):
    returned = threading.Event()
    returns = []

    def cancel_from_update(_):
        try:
            returns.append(session.cancel())
        except Exception as exc:
            returns.append(exc)
        finally:
            returned.set()

    with agent_peer(monkeypatch) as (peer, agent, _, waits, closes, _):
        session = handle(agent, callback=cancel_from_update)
        sibling = handle(agent, "sibling")
        original, request_id = sent_prompt(peer, session, "original")
        other, other_id = sent_prompt(peer, sibling, "independent")
        update(peer, session, chunk("cancel now"))
        returned_before_reply = returned.wait(PROGRESS)
        callback_outcome = returns.copy()
        frames = fence(peer)
        grace_waits, close_attempts = waits.copy(), len(closes)
        reply(peer, other_id)
        sibling_finished, sibling_result, sibling_error = outcome(other)
        still_pending = not original.done.is_set()

        if ending == "ignored":
            assert still_pending, "ignored cancellation completed the original prompt"
        elif ending == "rpc-error":
            peer.send(id=request_id, error=RPC_ERROR)
            with pytest.raises(Fault) as failure:
                original.result()
            assert failure.value.error == RPC_ERROR
        else:
            reply(peer, request_id, ending)
            assert original.result().stop_reason == ending
        trailing = fence(peer)

    assert returned_before_reply, "callback cancellation waited for the original prompt reply"
    assert frames == [cancel_frame(session)]
    assert trailing == []
    assert sibling_finished and sibling_error is None and sibling_result.stop_reason == "end_turn"
    assert (callback_outcome, grace_waits, close_attempts) == ([None], [], 0)


@isolated
def test_callback_exception_leaves_reader_delivering_updates_and_replies(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    updates = []
    first, later = chunk("raises"), chunk("still delivered")

    def callback(body):
        updates.append(body)
        if body == first:
            entered.set()
            assert release.wait(WAIT), "raising callback was never released"
            raise RuntimeError("update callback failed")

    with agent_peer(monkeypatch) as (peer, agent, marker, _, _, reader_errors):
        session = handle(agent, callback=callback)
        original, request_id = sent_prompt(peer, session, "original")
        sibling, sibling_id = sent_prompt(peer, handle(agent, "sibling"), "independent")
        try:
            update(peer, session, first)
            assert entered.wait(WAIT), "reader did not enter the first callback"
            update(peer, session, later)
            reply(peer, sibling_id)
            reply(peer, request_id)
            peer.send(method="peer/marker")
        finally:
            release.set()
        progressed = marker.wait(PROGRESS)
        sibling_result = outcome(sibling)
        original_result = outcome(original)
        delivered = updates.copy()

    assert progressed, (f"reader lost progress after the callback failed: errors={reader_errors!r}, "
                        f"updates={delivered!r}, sibling={sibling_result!r}, original={original_result!r}")
    assert delivered == [first, later]
    assert sibling_result[0] and sibling_result[2] is None and sibling_result[1].stop_reason == "end_turn"
    assert original_result[0] and original_result[2] is None
    assert original_result[1].text == "raisesstill delivered"


@isolated
def test_inbound_handler_failures_keep_both_prompts_running(monkeypatch):
    with agent_peer(monkeypatch) as (peer, agent, _, _, _, reader_errors):
        session = handle(agent)
        prompt, request_id = sent_prompt(peer, session, "original")
        sibling, sibling_id = sent_prompt(peer, handle(agent, "sibling"), "independent")

        permission_id = "malformed-permission"
        peer.send(id=permission_id, method="session/request_permission",
                  params={"sessionId": "unregistered", "options": [1]})
        assert peer.frame() == {"jsonrpc": "2.0", "id": permission_id,
                                "error": {"code": -32603, "message": "Internal error"}}

        update(peer, session, [1])
        update(peer, session, TOOL)
        update(peer, session, chunk(None))
        update(peer, session, chunk("valid answer"))
        reply(peer, request_id)
        reply(peer, sibling_id)

        result = prompt.result()
        assert result.stop_reason == sibling.result().stop_reason == "end_turn"
        assert result.text == "valid answer"
        assert call_fields(result) == [TOOL_FIELDS]
        assert fence(peer) == []

    assert reader_errors == []


def cancel_frame(session):
    return {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session.id}}


@contextmanager
def writer_gate(monkeypatch):
    armed, paused, release = threading.Event(), threading.Event(), threading.Event()
    make_poll = rpc.select.poll

    class Poll:
        def __init__(self):
            self.poller = make_poll()

        def register(self, fd, events):
            self.poller.register(fd, events)

        def poll(self, timeout):
            events = self.poller.poll(timeout)
            if armed.is_set() and any(flags & rpc.select.POLLOUT for _, flags in events):
                paused.set()
                assert release.wait(3 * WAIT), "writer was never released"
            return events

    monkeypatch.setattr(rpc.select, "poll", Poll)
    try:
        yield armed, paused, release
    finally:
        release.set()


@pytest.mark.parametrize("blocked", ["busy-output", "unwritten-prompt", "partial-prompt"])
@isolated
def test_cancel_queues_behind_paused_output(monkeypatch, blocked):
    with writer_gate(monkeypatch) as (armed, paused, release), agent_peer(monkeypatch) as (
        peer, agent, _, _, _, _
    ):
        session = handle(agent)
        text = "original"
        try:
            if blocked == "busy-output":
                prompt, request_id = sent_prompt(peer, session, text)
                armed.set()
                ordinary = peer.start_request("client/busy")
            elif blocked == "unwritten-prompt":
                armed.set()
                prompt = peer.run(lambda: session.prompt(text))
            else:
                fd = peer.connection.process.stdin.fileno()
                write = rpc.os.write

                def short_write(descriptor, data):
                    if descriptor == fd and not armed.is_set():
                        written = write(descriptor, data[:5])
                        armed.set()
                        return written
                    return write(descriptor, data)

                monkeypatch.setattr(rpc.os, "write", short_write)
                prompt = peer.run(lambda: session.prompt(text))

            assert paused.wait(WAIT)
            assert outcome(peer.run(session.cancel)) == (True, None, None)
            if blocked == "partial-prompt":
                peer.unread.extend(peer.available_bytes())
                assert bytes(peer.unread) == b'{"jso'
            else:
                assert peer.available_bytes() == b""
        finally:
            release.set()

        preceding = peer.frame()
        if blocked == "busy-output":
            assert preceding == request_frame(preceding["id"], "client/busy")
            peer.send(id=preceding["id"], result=None)
            assert ordinary.result() is None
        else:
            assert_prompt(preceding, session, text)
            request_id = preceding["id"]
        assert fence(peer) == [cancel_frame(session)]
        reply(peer, request_id)
        assert prompt.result().stop_reason == "end_turn"


@isolated
def test_cancel_without_a_prompt_precedes_a_later_prompt(monkeypatch):
    with writer_gate(monkeypatch) as (armed, paused, release), agent_peer(monkeypatch) as (
        peer, agent, _, _, _, _
    ):
        session = handle(agent)
        try:
            armed.set()
            ordinary = peer.start_request("client/busy")
            assert paused.wait(WAIT)
            busy_id = peer.admitted_after()
            assert outcome(peer.run(session.cancel)) == (True, None, None)
            prompt = peer.run(lambda: session.prompt("later"))
            prompt_id = peer.admitted_after(busy_id)
            assert peer.available_bytes() == b""
        finally:
            release.set()

        assert peer.frame() == request_frame(busy_id, "client/busy")
        peer.send(id=busy_id, result=None)
        assert ordinary.result() is None
        assert peer.frame() == cancel_frame(session)
        frame = peer.frame()
        assert_prompt(frame, session, "later")
        assert frame["id"] == prompt_id
        assert fence(peer) == []
        reply(peer, prompt_id)
        assert prompt.result().stop_reason == "end_turn"


@pytest.mark.parametrize("failure", ["close", "writer"])
@isolated
def test_terminal_failure_delivers_tool_evidence_while_callback_is_held(monkeypatch, failure):
    entered, release = threading.Event(), threading.Event()

    def hold_callback(body):
        if body == TOOL:
            entered.set()
            assert release.wait(3 * WAIT), "tool callback was never released"

    with agent_peer(monkeypatch) as (peer, agent, marker, _, _, _):
        session = handle(agent, callback=hold_callback)
        original, _ = sent_prompt(peer, session, "original")
        try:
            update(peer, session, TOOL)
            assert entered.wait(WAIT), "tool callback was not entered"
            if failure == "writer":
                write = rpc.os.write
                stdin = peer.connection.process.stdin.fileno()

                def fail_write(fd, data):
                    if fd == stdin:
                        raise BrokenPipeError("writer failed")
                    return write(fd, data)

                monkeypatch.setattr(rpc.os, "write", fail_write)
                closing = peer.start_request("client/fatal")
            else:
                closing = peer.run(peer.connection.close_input)
            finished, _, error = outcome(original)
            before = call_fields(error) if isinstance(error, Fault) else None
            if not peer.connection.process.stdout.closed:
                try:
                    update(peer, session, {"sessionUpdate": "tool_call_update", "toolCallId": "call-1",
                                           "title": "Later title", "status": "completed"})
                    peer.send(method="peer/marker")
                except BrokenPipeError:
                    pass
        finally:
            release.set()
        if failure == "writer":
            with pytest.raises(rpc.ConnectionClosed):
                closing.result()
        else:
            closing.result()
        # A reader that continues after closing input can deliver the queued follow-up.
        marker.wait(PROGRESS)
        peer.close_end(peer.output)
        peer.connection._reader.join(WAIT)
        assert not peer.connection._reader.is_alive(), "reader did not finish"
        after = call_fields(error) if isinstance(error, Fault) else None

    assert finished and isinstance(error, Fault), f"prompt outcome while callback was held: {error!r}"
    assert before == after == [TOOL_FIELDS]


@pytest.mark.parametrize("entry", ["registered-load", "unregistered-load", "new", "prompt", "request"])
@isolated
def test_reentry_is_refused_before_side_effects(monkeypatch, entry):
    returned = threading.Event()
    results, updates, preparations = [], [], []
    first, later = chunk("reenter"), chunk("still routed")

    def record_preparation(_, given):
        preparations.append(given)
        return {}

    def callback(body):
        updates.append(body)
        if body == first:
            try:
                results.append(reenter())
            except Exception as exc:
                results.append(exc)
            finally:
                returned.set()

    with agent_peer(monkeypatch) as (peer, agent, marker, _, _, _):
        session = handle(agent, callback=callback)
        target = handle(agent, "other")
        load_id = session.id if entry == "registered-load" else "unregistered"
        reenter = {
            "registered-load": lambda: agent.load_session(load_id, "/work", model="small", effort="low"),
            "unregistered-load": lambda: agent.load_session(load_id, "/work", model="small", effort="low"),
            "new": lambda: agent.new_session("/work", model="small", effort="low"),
            "prompt": lambda: target.prompt("reentry"),
            "request": lambda: peer.connection.request("client/reentry", {}),
        }[entry]
        monkeypatch.setattr(type(agent.profile), "session_params", record_preparation)
        routing = agent._sessions.copy()
        original, request_id = sent_prompt(peer, session, "original")
        if entry == "prompt":
            def prepare_turn(*args, **kwargs):
                preparations.append("turn")

            monkeypatch.setattr(_Turn, "__init__", prepare_turn)
        update(peer, session, first)
        returned_before_reply = returned.wait(PROGRESS)
        load_outcome = results.copy()
        wire = peer.available_bytes()
        routing_intact = agent._sessions == routing
        if returned_before_reply and routing_intact and not wire:
            queued = fence(peer)
            assert not original.done.is_set(), "original prompt completed before its reply"
            assert queued == [], f"reader reentry queued frames before refusal: {queued!r}"
            update(peer, session, later)
            assert checkpoint(peer, marker), "reader did not deliver the later update"
            reply(peer, request_id)
            assert original.result().text == "reenterstill routed"
        else:
            peer.run(peer.connection.close_input).result()
            assert returned.wait(WAIT), "transport close did not release the callback"

    assert returned_before_reply and routing_intact and wire == b"", (
        f"reader reentry returned={returned_before_reply}, routing intact={routing_intact}, wire={wire!r}"
    )
    assert len(load_outcome) == 1 and isinstance(load_outcome[0], SakshiAcpError)
    assert not isinstance(load_outcome[0], Fault)
    assert updates == [first, later]
    assert preparations == []


@isolated
def test_cancel_during_prompt_encoding(monkeypatch):
    encoding, release = threading.Event(), threading.Event()
    encode = rpc._encode

    def hold_encoding(message):
        if message.get("method") == "session/prompt":
            encoding.set()
            assert release.wait(3 * WAIT)
        return encode(message)

    with agent_peer(monkeypatch) as (peer, agent, _, _, closes, _):
        session = handle(agent)
        monkeypatch.setattr(rpc, "_encode", hold_encoding)
        try:
            prompt = peer.run(lambda: session.prompt("encoding"))
            assert encoding.wait(WAIT)
            finished, _, error = outcome(peer.run(session.cancel))
            assert (finished, error) == (True, None)
            assert fence(peer) == [cancel_frame(session)]
        finally:
            release.set()
        frame = peer.frame()
        assert_prompt(frame, session, "encoding")
        assert fence(peer) == []
        reply(peer, frame["id"])
        assert prompt.result().stop_reason == "end_turn"
        assert closes == []


@pytest.mark.parametrize("terminal", [False, True], ids=["successor", "closed"])
@isolated
def test_cancel_rechecks_target_after_encoding(monkeypatch, terminal):
    encoding, release = threading.Event(), threading.Event()
    encode = rpc._encode

    def hold_encoding(message):
        if message.get("method") == "session/cancel":
            encoding.set()
            assert release.wait(3 * WAIT)
        return encode(message)

    with agent_peer(monkeypatch) as (peer, agent, _, _, closes, _):
        session = handle(agent)
        predecessor, predecessor_id = sent_prompt(peer, session, "predecessor")
        monkeypatch.setattr(rpc, "_encode", hold_encoding)
        try:
            cancel = peer.run(session.cancel)
            assert encoding.wait(WAIT)
            if terminal:
                peer.run(peer.connection.close_input).result()
                with pytest.raises(Fault):
                    predecessor.result()
            else:
                reply(peer, predecessor_id)
                assert predecessor.result().stop_reason == "end_turn"
                successor, successor_id = sent_prompt(peer, session, "successor")
        finally:
            release.set()

        if terminal:
            with pytest.raises(CancelNotSent):
                cancel.result()
            assert peer.drain_to_eof() == b""
            return
        assert cancel.result() is None
        assert fence(peer) == []
        assert not successor.done.is_set()
        reply(peer, successor_id)
        assert successor.result().stop_reason == "end_turn"
        assert closes == []


@isolated
def test_prompt_admitted_during_cancel_encoding_is_sent_alone(monkeypatch):
    encoding, release = threading.Event(), threading.Event()
    encode = rpc._encode

    def hold_encoding(message):
        if message.get("method") == "session/cancel":
            encoding.set()
            assert release.wait(3 * WAIT)
        return encode(message)

    with agent_peer(monkeypatch) as (peer, agent, _, _, _, _):
        session = handle(agent)
        monkeypatch.setattr(rpc, "_encode", hold_encoding)
        try:
            cancel = peer.run(session.cancel)
            assert encoding.wait(WAIT)
            prompt, request_id = sent_prompt(peer, session, "admitted")
        finally:
            release.set()

        assert cancel.result() is None
        assert fence(peer) == []
        assert not prompt.done.is_set()
        reply(peer, request_id)
        assert prompt.result().stop_reason == "end_turn"


@pytest.mark.parametrize("progress", ["before-write", "would-block", "short-write"])
@isolated
def test_cancel_writer_respects_first_byte_boundary(monkeypatch, progress):
    with writer_gate(monkeypatch) as (armed, paused, release), agent_peer(monkeypatch) as (
        peer, agent, _, _, _, _
    ):
        session = handle(agent)
        predecessor, predecessor_id = sent_prompt(peer, session, "predecessor")
        fd = peer.connection.process.stdin.fileno()
        write = rpc.os.write
        attempts = []

        def write_cancel(descriptor, data):
            if descriptor == fd and not armed.is_set():
                attempts.append(bytes(data))
                armed.set()
                if progress == "would-block":
                    raise BlockingIOError()
                return write(descriptor, data[:5])
            return write(descriptor, data)

        monkeypatch.setattr(rpc.os, "write", write_cancel)
        try:
            if progress == "before-write":
                armed.set()
            assert outcome(peer.run(session.cancel)) == (True, None, None)
            assert paused.wait(WAIT), "writer did not reach the cancellation gate"
            reply(peer, predecessor_id)
            assert predecessor.result().stop_reason == "end_turn"
            successor = peer.run(lambda: session.prompt("successor"))
            successor_id = peer.admitted_after(predecessor_id)
        finally:
            release.set()

        frames = fence(peer)
        assert len(attempts) == (0 if progress == "before-write" else 1)
        expected = [cancel_frame(session)] if progress == "short-write" else []
        assert frames[:-1] == expected
        assert_prompt(frames[-1], session, "successor")
        assert frames[-1]["id"] == successor_id
        reply(peer, successor_id)
        assert successor.result().stop_reason == "end_turn"


@pytest.mark.parametrize("response", [
    {"result": None}, {"result": []}, {"result": {}}, {"result": {"stopReason": ""}},
    {"result": {"stopReason": 1}}, {"error": {}}, {},
])
@isolated
def test_malformed_prompt_reply_keeps_tool_evidence(monkeypatch, response):
    with agent_peer(monkeypatch) as (peer, agent, _, _, _, _):
        session = handle(agent)
        prompt, request_id = sent_prompt(peer, session, "original")
        update(peer, session, TOOL)
        peer.send(id=request_id, **response)
        with pytest.raises(Fault) as failure:
            prompt.result()
        assert failure.value.kind == "other"
        assert call_fields(failure.value) == [TOOL_FIELDS]
        assert peer.run(session.cancel).result() is None
        assert fence(peer) == [cancel_frame(session)]
        successor, successor_id = sent_prompt(peer, session, "successor")
        reply(peer, successor_id)
        assert successor.result().tool_calls == []


@pytest.mark.parametrize("update_first", [True, False], ids=["account-first", "retire-first"])
@isolated
def test_terminal_retirement_serializes_with_accounting(monkeypatch, update_first):
    entered, release = threading.Event(), threading.Event()
    record = _Turn._record_call

    with agent_peer(monkeypatch) as (peer, agent, marker, _, _, _):
        delivered = []
        session = handle(agent, callback=delivered.append)
        prompt, _ = sent_prompt(peer, session, "original")
        if update_first:
            def hold_record(turn, body):
                entered.set()
                assert release.wait(3 * WAIT)
                record(turn, body)

            monkeypatch.setattr(_Turn, "_record_call", hold_record)
        else:
            terminate = peer.connection._terminate_locked

            def hold_termination(reason):
                entered.set()
                assert release.wait(3 * WAIT)
                terminate(reason)

            monkeypatch.setattr(peer.connection, "_terminate_locked", hold_termination)

        closing = None
        try:
            if update_first:
                update(peer, session, TOOL)
            else:
                closing = peer.run(peer.connection.close_input)
            assert entered.wait(WAIT)
            if update_first:
                closing = peer.run(peer.connection.close_input)
                assert not prompt.done.wait(PROGRESS)
            else:
                update(peer, session, TOOL)
        finally:
            release.set()

        closing.result()
        with pytest.raises(Fault) as failure:
            prompt.result()
        expected = [TOOL_FIELDS] if update_first else []
        assert call_fields(failure.value) == expected
        assert checkpoint(peer, marker)
        assert delivered == [TOOL]
        assert call_fields(failure.value) == expected
