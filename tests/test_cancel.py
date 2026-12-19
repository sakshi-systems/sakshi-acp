"""Prompt ownership and cancellation over an agent connection with local pipes."""

from contextlib import contextmanager
import json
import os
import threading
import time

import pytest

import sakshi_acp
from sakshi_acp import Agent, Fault, Given, SakshiAcpError, Session, rpc
from sakshi_acp.session import _Turn

from pipe_peer import PROGRESS, WAIT, isolated, pipe_peer, request_frame

RPC_ERROR = {"code": -32000, "message": "prompt failed", "data": {"detail": "peer"}}
TOOL = {"sessionUpdate": "tool_call", "toolCallId": "call-1", "name": "Read",
        "kind": "read", "title": "Read notes", "status": "in_progress"}
TOOL_FIELDS = ("call-1", "Read", "read", "Read notes", "in_progress")


@contextmanager
def agent_peer(monkeypatch):
    agent = Agent.__new__(Agent)
    agent.profile = sakshi_acp.AGENTS["codex"]
    agent.quota = None
    agent._sessions = {}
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


@isolated
def test_prompt_ownership_across_handles(monkeypatch):
    initiating_updates, registered_updates = [], []
    with agent_peer(monkeypatch) as (peer, agent, _, _, _, _):
        original = handle(agent, callback=initiating_updates.append, given=Given(allowed_tools=("read",)))
        registered = handle(agent, callback=registered_updates.append, given=Given(denied_tools=("read",)))
        sibling = handle(agent, "sibling")
        prompt, request_id = sent_prompt(peer, original, "original")

        wrong_cancel = outcome(peer.run(registered.cancel))
        wrong_cancel_wire = peer.available_bytes()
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
        "wrong-handle cancel": (True, None, None), "cancel bytes": b"",
        "competing prompt refused": True, "competing bytes": b"",
        "initiating updates": [text, TOOL], "registered updates": [],
        "turn evidence": ("original answer", [TOOL_FIELDS]),
        "permission reply": {"jsonrpc": "2.0", "id": "permission",
                             "result": {"outcome": {"outcome": "selected", "optionId": "allow"}}},
    }
    assert original_pending and sibling_reason == "end_turn"


@isolated
def test_interrupt_before_prompt_publication(monkeypatch):
    interrupt = KeyboardInterrupt("encoding interrupted")
    dumps = rpc.json.dumps

    def interrupt_encoding(message, *args, **kwargs):
        if (message.get("method") == "session/prompt"
                and message["params"]["prompt"][0]["text"] == "original"):
            raise interrupt
        return dumps(message, *args, **kwargs)

    with agent_peer(monkeypatch) as (peer, agent, _, _, _, _):
        session = handle(agent)
        monkeypatch.setattr(rpc.json, "dumps", interrupt_encoding)
        observed = outcome(peer.run(lambda: session.prompt("original")))
        wire = peer.available_bytes()
        successor, successor_id = sent_prompt(peer, session, "successor")
        reply(peer, successor_id)
        assert successor.result().stop_reason == "end_turn"
        trailing = fence(peer)

    assert observed == (True, None, interrupt)
    assert wire == b"" and trailing == []


@pytest.mark.parametrize("point", ["completion-wait", "after-publication"])
@isolated
def test_interrupt_after_prompt_publication(monkeypatch, point):
    interrupt = KeyboardInterrupt(point)
    release = threading.Event()
    queued_interrupt = point == "after-publication"
    if queued_interrupt:
        write = rpc.Connection._write

        def held_writer(connection):
            if release.wait(3 * WAIT):
                write(connection)

        monkeypatch.setattr(rpc.Connection, "_write", held_writer)

    with agent_peer(monkeypatch) as (peer, agent, marker, _, _, _):
        try:
            session = handle(agent)
            admit = peer.connection._admit

            def interrupt_wait(*args, **kwargs):
                assert release.wait(WAIT), "prompt was never observed on the wire"
                raise interrupt

            def admit_original(message, *, request=None, **kwargs):
                original = (message.get("method") == "session/prompt"
                            and message["params"]["prompt"][0]["text"] == "original")
                if original and not queued_interrupt:
                    request[1].done.wait = interrupt_wait
                frame = admit(message, request=request, **kwargs)
                if original and queued_interrupt:
                    raise interrupt
                return frame

            monkeypatch.setattr(peer.connection, "_admit", admit_original)
            if queued_interrupt:
                prompt = peer.run(lambda: session.prompt("original"))
            else:
                prompt, request_id = sent_prompt(peer, session, "original")
                release.set()

            interrupted = outcome(prompt)
            probe = peer.run(lambda: session.prompt("competing"))
            refused, _, error = outcome(probe)
            held_wire = peer.available_bytes() if queued_interrupt else b""
        finally:
            release.set()

        frames = fence(peer)
        if queued_interrupt:
            assert frames, "the admitted prompt disappeared before the writer could send it"
            original_frame, *frames = frames
            assert_prompt(original_frame, session, "original")
            request_id = original_frame["id"]

        reply(peer, request_id, "original")
        assert checkpoint(peer, marker), "reader did not accept the original reply"
        # Release a wrongly admitted probe so the successor check can still run.
        for message in frames:
            if message.get("method") == "session/prompt":
                reply(peer, message["id"])
        assert probe.done.wait(WAIT), "competing caller did not finish"

        successor, successor_id = sent_prompt(peer, session, "successor")
        reply(peer, request_id, "stale")
        assert checkpoint(peer, marker), "reader did not process the stale reply"
        successor_pending = not successor.done.is_set()
        reply(peer, successor_id, "successor")
        successor_reason = successor.result().stop_reason
        trailing = fence(peer)

    assert interrupted == (True, None, interrupt)
    assert held_wire == b"", "the writer sent bytes before the ownership probe finished"
    assert refused and isinstance(error, SakshiAcpError) and not isinstance(error, Fault), (
        f"interruption released the outstanding prompt: frames={frames!r}, outcome={error!r}"
    )
    assert frames == trailing == []
    assert successor_pending and successor_reason == "successor"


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
            cancel_wire = peer.available_bytes()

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
        "cancel": (True, None, None), "wire": b"", "grace waits": [], "close attempts": 0,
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
    assert {"cancel": cancel, "wire": wire, "grace waits": waits, "close attempts": len(closes)} == {
        "cancel": (True, None, None), "wire": b"", "grace waits": [], "close attempts": 0,
    }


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
        wire = peer.available_bytes()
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
    assert wire.endswith(b"\n") and wire.count(b"\n") == 1 and trailing == [], wire
    assert json.loads(wire) == {"jsonrpc": "2.0", "method": "session/cancel",
                                "params": {"sessionId": session.id}}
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


def fill_idle_pipe(peer):
    connection = peer.connection
    assert connection._lock.acquire(timeout=WAIT), "could not inspect writer state"
    try:
        assert not connection._outgoing, "ordinary writer still owns a frame"
        fd = connection.process.stdin.fileno()
        assert not os.get_blocking(fd)
    finally:
        connection._lock.release()
    size = 0
    # Finish with single-byte writes so even an atomic cancel cannot fit.
    for block in (b"!" * os.fpathconf(fd, "PC_PIPE_BUF"), b"!"):
        while True:
            try:
                size += os.write(fd, block)
            except BlockingIOError:
                break
    assert size > 0
    return size


@pytest.mark.parametrize("blocked", ["partial-prompt", "idle-writer"])
@isolated
def test_full_pipe_cancel_returns_without_leaving_a_frame(monkeypatch, blocked):
    with agent_peer(monkeypatch) as (peer, agent, _, waits, closes, _):
        session = handle(agent)
        idle = outcome(peer.run(session.cancel))
        idle_wire = peer.available_bytes()
        if blocked == "partial-prompt":
            text = "x" * (2 * 1024 * 1024)
            prompt = peer.run(lambda: session.prompt(text))
            peer.pause_at_partial_frame()
        else:
            prompt, request_id = sent_prompt(peer, session, "fully sent")
            filler_size = fill_idle_pipe(peer)

        cancel = peer.run(session.cancel)
        finished, value, error = outcome(cancel)
        grace_waits, close_attempts = waits.copy(), len(closes)
        if blocked == "partial-prompt":
            frame = peer.frame()
            assert_prompt(frame, session, text)
            request_id = frame["id"]
        else:
            deadline = time.monotonic() + WAIT
            remaining = filler_size
            while remaining:
                chunk_bytes = peer.read(deadline, size=min(remaining, 65536))
                assert chunk_bytes and chunk_bytes == b"!" * len(chunk_bytes), "filler bytes were altered"
                remaining -= len(chunk_bytes)

        assert cancel.done.wait(WAIT), "cancel did not return even after draining"
        trailing = fence(peer)
        reply(peer, request_id)
        assert prompt.result().stop_reason == "end_turn"
        peer.run(peer.connection.close_input).result()
        tail = peer.drain_to_eof()

    cancel_not_sent = getattr(sakshi_acp, "CancelNotSent", None)
    assert finished, (f"cancel waited for pipe capacity ({blocked}), then returned "
                      f"{cancel.value!r} / {cancel.error!r}; trailing frames: {trailing!r}")
    assert cancel_not_sent is not None and isinstance(error, cancel_not_sent), (value, error, trailing)
    assert isinstance(error, SakshiAcpError)
    assert (trailing, tail, grace_waits, close_attempts) == ([], b"", [], 0)
    assert (idle, idle_wire) == ((True, None, None), b"")


@isolated
def test_terminal_failure_delivers_tool_evidence_while_callback_is_held(monkeypatch):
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
        closing.result()
        # A reader that continues after closing input can deliver the queued follow-up.
        marker.wait(PROGRESS)
        peer.close_end(peer.output)
        peer.connection._reader.join(WAIT)
        assert not peer.connection._reader.is_alive(), "reader did not finish"
        after = call_fields(error) if isinstance(error, Fault) else None

    assert finished and isinstance(error, Fault), f"prompt outcome while callback was held: {error!r}"
    assert before == after == [TOOL_FIELDS]


@pytest.mark.parametrize("registered", [True, False], ids=["registered-id", "unregistered-id"])
@isolated
def test_load_reentry_is_refused_before_sending_or_changing_routing(monkeypatch, registered):
    returned = threading.Event()
    results, updates = [], []
    first, later = chunk("load here"), chunk("still routed")

    def callback(body):
        updates.append(body)
        if body == first:
            try:
                results.append(agent.load_session(load_id, "/work", model="small", effort="low"))
            except Exception as exc:
                results.append(exc)
            finally:
                returned.set()

    with agent_peer(monkeypatch) as (peer, agent, marker, _, _, _):
        session = handle(agent, callback=callback)
        load_id = session.id if registered else "unregistered"
        routing = agent._sessions.copy()
        original, request_id = sent_prompt(peer, session, "original")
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
            assert original.result().text == "load herestill routed"
        else:
            peer.run(peer.connection.close_input).result()
            assert returned.wait(WAIT), "transport close did not release the callback"

    assert returned_before_reply and routing_intact and wire == b"", (
        f"reader reentry returned={returned_before_reply}, routing intact={routing_intact}, wire={wire!r}"
    )
    assert len(load_outcome) == 1 and isinstance(load_outcome[0], SakshiAcpError)
    assert not isinstance(load_outcome[0], Fault)
    assert updates == [first, later]
