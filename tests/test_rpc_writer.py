"""Connection writer and shutdown behavior over real local pipes."""

from contextlib import ExitStack
import gc
import os
import select
import threading
import time
import weakref

import pytest

from sakshi_acp import rpc
from sakshi_acp.rpc import Connection, ConnectionClosed, RpcError

from pipe_peer import PROGRESS, WAIT, isolated, outcomes_before_release, pipe_peer, request_frame

PAYLOAD = {"text": "x" * (2 * 1024 * 1024)}


def assert_closed(outcomes):
    for index, (finished, error) in enumerate(outcomes):
        assert finished, f"caller {index} was still waiting before peer release"
        assert isinstance(error, ConnectionClosed), f"caller {index} received {error!r}"


@isolated
def test_ordered_frames_and_reader_progress_during_partial_write():
    marker = threading.Event()
    permission_id = "permission-1"
    permission_result = {"outcome": {"outcome": "selected", "optionId": "allow"}}

    def on_notification(method, params):
        if (method, params) == ("peer/marker", {"after": permission_id}):
            marker.set()

    with pipe_peer(lambda method, params: permission_result, on_notification) as peer:
        connection = peer.connection
        notification = peer.run(lambda: connection.notify("client/large", PAYLOAD))
        peer.pause_at_partial_frame()
        request = peer.start_request("client/request")
        request_id = peer.admitted_after()
        peer.send(id=permission_id, method="session/request_permission", params={})
        peer.send(method="peer/marker", params={"after": permission_id})
        reader_progressed = marker.wait(PROGRESS)
        notification_pending = not notification.done.is_set()

        first = peer.frame()
        notification_result = notification.result()
        assert marker.wait(WAIT), "reader did not deliver the marker after draining"
        # The marker follows the permission dispatch. The fence marks the expected last frame.
        fence = peer.run(lambda: connection.notify("client/fence", {}))
        remaining = [peer.frame() for _ in range(3)]
        fence.result()
        peer.send(id=request_id, result={"answer": "ok"})
        request_result = request.result()
        closing = peer.run(connection.close_input)
        trailing = peer.drain_to_eof()
        closing.result()

    assert reader_progressed, "the permission reply blocked reader progress on a full pipe"
    assert notification_pending, "notify returned before its frame was written"
    assert notification_result is None
    assert first == {"jsonrpc": "2.0", "method": "client/large", "params": PAYLOAD}
    assert remaining == [
        request_frame(request_id, "client/request"),
        {"jsonrpc": "2.0", "id": permission_id, "result": permission_result},
        {"jsonrpc": "2.0", "method": "client/fence", "params": {}},
    ]
    assert not trailing, "unexpected bytes after the final frame"
    assert request_result == {"answer": "ok"}


@isolated
def test_close_releases_callers_and_preserves_an_accepted_reply(monkeypatch):
    marker = threading.Event()
    reply_waiting = threading.Event()
    release_reply = threading.Event()
    accepted = rpc._Pending()
    wait_for_reply = accepted.done.wait

    def hold_accepted_reply(*args, **kwargs):
        ready = wait_for_reply(*args, **kwargs)
        if ready:
            reply_waiting.set()
            assert release_reply.wait(3 * WAIT), "accepted caller was never released"
        return ready

    monkeypatch.setattr(accepted.done, "wait", hold_accepted_reply)

    def on_notification(method, params):
        if method == "peer/reply-accepted":
            marker.set()

    with pipe_peer(on_notification=on_notification) as peer:
        connection = peer.connection
        closes = []
        for endpoint in ("stdin", "stdout"):
            stream = getattr(connection.process, endpoint)
            close = stream.close

            def count_close(endpoint=endpoint, close=close):
                closes.append(endpoint)
                close()

            monkeypatch.setattr(stream, "close", count_close)

        try:
            with monkeypatch.context() as patch:
                patch.setattr(rpc, "_Pending", lambda: accepted)
                answered, answered_id = peer.sent_request("client/answered")
            waiting, waiting_id = peer.sent_request("client/unanswered")
            peer.send(id=answered_id, result={"accepted": True})
            peer.send(method="peer/reply-accepted")
            assert marker.wait(WAIT), "reader did not reach the marker after the reply"
            assert reply_waiting.wait(WAIT), "accepted reply did not reach the caller gate"

            partial = peer.start_request("client/partial", PAYLOAD)
            peer.pause_at_partial_frame()
            partial_id = peer.admitted_after(waiting_id)
            queued = peer.start_request("client/queued")
            peer.admitted_after(waiting_id, partial_id)

            closing = peer.run(connection.close_input)
            close_outcome, *caller_outcomes = outcomes_before_release(closing, waiting, partial, queued)
            answer_held = not answered.done.is_set()
            wire = peer.drain_to_eof()
            closing.result()
            release_reply.set()
            accepted_result = answered.result()

            peer.run(connection.close_input).result()
            peer.close_end(peer.output)
            connection._reader.join(WAIT)
            assert not connection._reader.is_alive(), "reader did not finish after EOF"
            peer.run(connection.close_input).result()
            endpoint_closes = closes.copy()
        finally:
            release_reply.set()

    assert close_outcome[0], "close_input blocked while the peer paused draining"
    assert_closed(caller_outcomes)
    assert answer_held and accepted_result == {"accepted": True}
    assert b"\n" not in wire, "closing input completed a blocked or queued frame"
    # A full pipe reaches the payload. Every byte after its opening quote belongs to it.
    _, key, tail = wire.partition(b'"text"')
    _, quote, text = tail.partition(b'"')
    assert key and quote and text and not text.strip(b"x"), "queued bytes reached the partial frame"
    assert len(text) < len(PAYLOAD["text"]), "close left no unwritten payload bytes"
    assert endpoint_closes.count("stdin") == 1
    assert endpoint_closes.count("stdout") == 1


@isolated
def test_eof_releases_outstanding_requests():
    with pipe_peer() as peer:
        callers = [peer.sent_request(f"client/wait-{index}")[0] for index in range(3)]
        peer.close_end(peer.output)
        outcomes = outcomes_before_release(*callers)
        assert peer.drain_to_eof() == b"", "unexpected bytes before connection input EOF"

    assert_closed(outcomes)


@isolated
def test_broken_pipe_releases_outstanding_requests_while_stdout_stays_open():
    with pipe_peer() as peer:
        callers = [peer.sent_request(f"client/wait-{index}")[0] for index in range(3)]
        peer.close_end(peer.input)
        failed_write = peer.start_request("client/broken")
        outcomes = outcomes_before_release(failed_write, *callers)
        deadline = time.monotonic() + PROGRESS
        while not peer.connection.process.stdin.closed and time.monotonic() < deadline:
            time.sleep(0.005)
        input_closed = peer.connection.process.stdin.closed

    assert input_closed, "broken pipe left stdin open while peer stdout was still open"
    assert_closed(outcomes)


@isolated
def test_malformed_matched_error_releases_only_its_waiter():
    with pipe_peer() as peer:
        connection = peer.connection
        matched, matched_id = peer.sent_request("client/malformed")
        sibling, sibling_id = peer.sent_request("client/sibling")
        assert connection._lock.acquire(timeout=WAIT), "could not inspect the matched waiter"
        try:
            completion = connection._pending[matched_id].done
        finally:
            connection._lock.release()
        try:
            malformed = {"jsonrpc": "2.0", "id": matched_id, "error": ["invalid"]}
            dispatch = peer.run(lambda: connection._dispatch(malformed))
            assert dispatch.done.wait(WAIT), "dispatch did not return for a malformed error"
            peer.send(id=sibling_id, result={"sibling": "ok"})
            sibling_result = sibling.result()
            (matched_finished, matched_error), = outcomes_before_release(matched)
        finally:
            # The malformed response can remove the waiter before setting its event.
            completion.set()

    assert matched_finished, f"malformed error stranded its waiter (dispatch error: {dispatch.error!r})"
    assert isinstance(matched_error, RpcError) and not isinstance(matched_error, ConnectionClosed)
    assert dispatch.error is None
    assert sibling_result == {"sibling": "ok"}


@isolated
def test_notification_completes_after_short_writes_and_backpressure(monkeypatch):
    ready_again = threading.Event()
    release = threading.Event()
    make_poll = select.poll
    write = os.write
    offsets = []

    class Poll:
        def __init__(self):
            self.poller = make_poll()

        def register(self, fd, events):
            self.poller.register(fd, events)

        def poll(self, timeout):
            events = self.poller.poll(timeout)
            if events and len(offsets) == 2:
                ready_again.set()
                assert release.wait(WAIT)
            return events

    def short_write(fd, data):
        offsets.append(len(data))
        if len(offsets) == 2:
            raise BlockingIOError
        return write(fd, data[:7])

    monkeypatch.setattr(select, "poll", Poll)
    monkeypatch.setattr(os, "write", short_write)
    with pipe_peer() as peer:
        notification = peer.run(lambda: peer.connection.notify("client/short", {"text": "α"}))
        try:
            assert ready_again.wait(WAIT)
            assert not notification.done.is_set()
        finally:
            release.set()
        assert peer.frame() == {"jsonrpc": "2.0", "method": "client/short", "params": {"text": "α"}}
        assert notification.result() is None
        assert offsets[0] - 7 == offsets[1] == offsets[2]
        assert offsets[-1] <= 7


@isolated
def test_stale_readiness_cannot_write_to_a_reused_descriptor(monkeypatch):
    polled = threading.Event()
    release = threading.Event()
    make_poll = select.poll

    class Poll:
        def __init__(self):
            self.poller = make_poll()

        def register(self, fd, events):
            self.poller.register(fd, events)

        def poll(self, timeout):
            events = self.poller.poll(timeout)
            if events:
                polled.set()
                assert release.wait(WAIT)
            return events

    monkeypatch.setattr(select, "poll", Poll)
    with pipe_peer() as peer:
        connection = peer.connection
        fd = connection.process.stdin.fileno()
        with ExitStack() as replacement:
            read, write = os.pipe()
            replacement.callback(os.close, read)
            replacement.callback(os.close, write)
            os.set_blocking(read, False)
            try:
                notification = peer.run(lambda: connection.notify("client/stale", {}))
                assert polled.wait(WAIT)
                peer.run(connection.close_input).result()
                assert_closed(outcomes_before_release(notification))
                assert peer.drain_to_eof() == b""
                os.dup2(write, fd)
                replacement.callback(os.close, fd)
            finally:
                release.set()
                connection._writer.join(WAIT)
            assert not connection._writer.is_alive()
            with pytest.raises(BlockingIOError):
                os.read(read, 1)


@isolated
def test_zero_write_fails_notification_and_pending_request(monkeypatch):
    with pipe_peer() as peer:
        request, _ = peer.sent_request("client/pending")
        monkeypatch.setattr(os, "write", lambda fd, data: 0)
        notification = peer.run(lambda: peer.connection.notify("client/zero-write", {}))
        assert_closed(outcomes_before_release(notification, request))
        assert peer.drain_to_eof() == b""
        assert not peer.connection.process.stdout.closed


@isolated
def test_failed_encoding_and_admission_leave_no_pending_requests_or_bytes(monkeypatch):
    with pipe_peer() as peer:
        connection = peer.connection
        with pytest.raises(TypeError):
            connection.request("client/unserializable", {"object": object()})
        with monkeypatch.context() as patch:
            def fail():
                raise RuntimeError("admission interrupted")

            patch.setattr(connection._ready, "notify", fail)
            with pytest.raises(RuntimeError, match="admission interrupted"):
                connection.request("client/unadmitted", {})
        with connection._lock:
            assert not connection._pending
            assert not connection._outgoing
        sibling, sibling_id = peer.sent_request("client/sibling")
        peer.send(id=sibling_id, result="ok")
        assert sibling.result() == "ok"


@isolated
def test_response_ids_and_outcomes_are_validated_independently():
    marker = threading.Event()
    with pipe_peer(on_notification=lambda method, params: marker.set()) as peer:
        zero, zero_id = peer.sent_request("client/null")
        one, one_id = peer.sent_request("client/raw-error")
        assert (zero_id, one_id) == (0, 1)
        for malformed_id in (None, False, True, 0.0, 1.0, "0", [], {}):
            peer.send(id=malformed_id, result="wrong waiter")
        peer.send(method="peer/marker")
        assert marker.wait(WAIT)
        assert not zero.done.is_set() and not one.done.is_set()

        for malformed in ({"error": None}, {"error": {"code": True, "message": "bad"}},
                          {"error": {"code": -1, "message": []}}, {"error": {}},
                          {"result": None, "error": {"code": -1, "message": "conflict"}}, {}):
            request, request_id = peer.sent_request("client/malformed")
            peer.send(id=request_id, **malformed)
            with pytest.raises(RpcError) as error:
                request.result()
            assert not isinstance(error.value, ConnectionClosed)

        raw = {"code": -123, "message": "agent error", "data": [1, {"detail": "raw"}]}
        peer.send(id=one_id, error=raw)
        peer.send(id=zero_id, result=None)
        with pytest.raises(RpcError) as error:
            one.result()
        assert error.value.as_dict() == raw
        assert zero.result() is None


@isolated
def test_close_wins_during_response_validation(monkeypatch):
    validating = threading.Event()
    release = threading.Event()
    from_wire = RpcError.from_wire

    def validate(error):
        validating.set()
        assert release.wait(WAIT)
        return from_wire(error)

    monkeypatch.setattr(RpcError, "from_wire", validate)
    with pipe_peer() as peer:
        request, request_id = peer.sent_request("client/validating")
        peer.send(id=request_id, error={"code": -1, "message": "agent error"})
        try:
            assert validating.wait(WAIT)
            peer.run(peer.connection.close_input).result()
            assert_closed(outcomes_before_release(request))
        finally:
            release.set()


@isolated
def test_delayed_direct_reader_closes_stdout_after_input_close(monkeypatch):
    release = threading.Event()
    read = Connection._read

    def delayed_read(connection):
        assert release.wait(WAIT)
        read(connection)

    monkeypatch.setattr(Connection, "_read", delayed_read)
    with pipe_peer() as peer:
        connection = peer.connection
        try:
            peer.run(connection.close_input).result()
        finally:
            release.set()
        connection._reader.join(WAIT)
        assert not connection._reader.is_alive()
        assert connection.process.stdout.closed


@isolated
def test_idle_writer_releases_completed_frame(monkeypatch):
    idle = threading.Event()
    frames = []
    make_frame = rpc._Frame

    def track_frame(data):
        frame = make_frame(data)
        frames.append(weakref.ref(frame))
        return frame

    monkeypatch.setattr(rpc, "_Frame", track_frame)
    with pipe_peer() as peer:
        connection = peer.connection
        wait_for = connection._ready.wait_for

        def observe_idle(predicate):
            if frames and not connection._outgoing:
                idle.set()
            return wait_for(predicate)

        monkeypatch.setattr(connection._ready, "wait_for", observe_idle)
        notification = peer.run(lambda: connection.notify("client/complete", {}))
        assert peer.frame()["method"] == "client/complete"
        assert notification.result() is None
        assert idle.wait(WAIT)
        frame, = frames
        gc.collect()
        assert frame() is None
