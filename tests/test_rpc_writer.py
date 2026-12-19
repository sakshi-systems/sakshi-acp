"""Connection writer and shutdown behavior over real local pipes."""

from contextlib import ExitStack, contextmanager, suppress
from functools import wraps
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from sakshi_acp import rpc
from sakshi_acp.rpc import Connection, ConnectionClosed, RpcError

WAIT = 5
PROGRESS = 1
PAYLOAD = {"text": "x" * (2 * 1024 * 1024)}


CASE_TIMEOUT = 20
CHILD_NODE = "SAKSHI_RPC_WRITER_CHILD"


def isolated(case):
    """Keep even a permanently blocked stream owner inside one disposable child."""
    node = f"{Path(__file__).resolve()}::{case.__name__}"
    marker = f"completed pipe case: {case.__name__}"

    @wraps(case)
    def run(*args, **kwargs):
        child = os.environ.get(CHILD_NODE)
        if child is not None:
            if child != node:
                pytest.fail("unexpected pipe case in isolated child")
            try:
                return case(*args, **kwargs)
            finally:
                print(marker, flush=True)

        env = {**os.environ, CHILD_NODE: node, "PYTEST_ADDOPTS": ""}
        command = [sys.executable, *(["-O"] * sys.flags.optimize),
                   "-m", "pytest", "-q", "-s", "--assert=rewrite", "--tb=short", node]
        try:
            # run kills and reaps its own child on timeout.
            result = subprocess.run(command, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, timeout=CASE_TIMEOUT)
        except subprocess.TimeoutExpired:
            pytest.fail(f"pipe harness timed out after {CASE_TIMEOUT}s: {node}", pytrace=False)
        if result.returncode not in (0, 1) or marker not in result.stdout.splitlines():
            pytest.fail(f"pipe harness did not finish (exit {result.returncode}):\n{result.stdout}",
                        pytrace=False)
        if result.returncode:
            pytest.fail(result.stdout, pytrace=False)

    return run


class Worker:
    def __init__(self, action):
        self.value = None
        self.error = None
        self.done = threading.Event()

        def run():
            try:
                self.value = action()
            except BaseException as exc:
                self.error = exc
            finally:
                self.done.set()

        self.thread = threading.Thread(target=run, daemon=True)

    def result(self):
        assert self.done.wait(WAIT), "worker did not return"
        if self.error is not None:
            raise self.error
        return self.value


class PipePeer:
    def __init__(self, resources, on_request, on_notification):
        self.resources = resources
        self.streams_safe_to_close = True
        self.input, stdin = self._pipe()
        stdout, self.output = self._pipe()
        process = SimpleNamespace(
            stdin=self._stream(stdin, "w"),
            stdout=self._stream(stdout, "r"),
        )
        os.set_blocking(self.input[0], False)
        os.set_blocking(self.output[0], False)
        self.workers = []
        self.unread = bytearray()
        self.streams_safe_to_close = False
        self.connection = Connection(process, on_request, on_notification)

    def _pipe(self):
        read, write = os.pipe()
        ends = [read], [write]
        for end in ends:
            self.resources.callback(self.close_end, end)
        return ends

    @staticmethod
    def close_end(end):
        if end:
            os.close(end.pop())

    def _stream(self, end, mode):
        stream = os.fdopen(end[0], mode, encoding="utf-8")
        end.pop()

        def close():
            # A thread that missed its join deadline may hold the stream lock.
            if self.streams_safe_to_close and not stream.closed:
                # Closing stdin can retry a previously failed flush.
                with suppress(BrokenPipeError):
                    stream.close()

        self.resources.callback(close)
        return stream

    def run(self, action):
        worker = Worker(action)
        self.workers.append(worker)
        worker.thread.start()
        return worker

    def send(self, **message):
        line = memoryview((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode("utf-8"))
        deadline = time.monotonic() + WAIT
        fd = self.output[0]
        while line:
            _, writable, _ = select.select([], [fd], [], max(0, deadline - time.monotonic()))
            assert writable and time.monotonic() < deadline, "peer could not send an inbound frame"
            try:
                line = line[os.write(fd, line):]
            except BlockingIOError:
                continue

    def read(self, deadline, size=65536, *, timeout_message="peer timed out reading connection input"):
        fd = self.input[0]
        while True:
            readable, _, _ = select.select([fd], [], [], max(0, deadline - time.monotonic()))
            assert readable and time.monotonic() < deadline, timeout_message
            try:
                return os.read(fd, size)
            except BlockingIOError:
                continue

    def frame(self):
        deadline = time.monotonic() + WAIT
        while (newline := self.unread.find(b"\n")) < 0:
            chunk = self.read(deadline)
            assert chunk, "connection input ended before a complete frame arrived"
            self.unread.extend(chunk)
        frame = json.loads(self.unread[:newline])
        del self.unread[:newline + 1]
        return frame

    def pause_at_partial_frame(self):
        deadline = time.monotonic() + WAIT
        assert not self.unread
        self.unread.extend(self.read(deadline, size=1))
        assert self.unread == b"{", "expected the start of an unfinished JSON frame"
        stdin = self.connection.process.stdin.fileno()
        poll = threading.Event()
        while select.select([], [stdin], [], 0)[1]:
            assert time.monotonic() < deadline, "large frame did not saturate the pipe"
            poll.wait(0.005)

    def drain_to_eof(self):
        deadline = time.monotonic() + WAIT
        while chunk := self.read(deadline, timeout_message="connection input did not reach EOF"):
            self.unread.extend(chunk)
        return bytes(self.unread)

    def start_request(self, method, params=None):
        return self.run(lambda: self.connection.request(method, {} if params is None else params))

    def sent_request(self, method):
        worker = self.start_request(method)
        frame = self.frame()
        assert frame == request_frame(frame["id"], method)
        return worker, frame["id"]

    def admitted_after(self, *known_ids):
        connection = self.connection
        known_ids = set(known_ids)
        deadline = time.monotonic() + WAIT
        poll = threading.Event()
        while (remaining := deadline - time.monotonic()) > 0:
            if connection._lock.acquire(timeout=remaining):
                try:
                    admitted = connection._pending.keys() - known_ids
                finally:
                    connection._lock.release()
                if admitted:
                    request_id, = admitted
                    return request_id
            poll.wait(min(0.005, max(0, deadline - time.monotonic())))
        pytest.fail("request was not admitted while the pipe was paused")

    def cleanup(self):
        self.close_end(self.input)
        self.close_end(self.output)
        threads = [self.connection._reader, *(worker.thread for worker in self.workers)]
        deadline = time.monotonic() + WAIT
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))
        self.streams_safe_to_close = not any(thread.is_alive() for thread in threads)
        assert self.streams_safe_to_close, "pipe peer left a thread running"


@contextmanager
def pipe_peer(on_request=None, on_notification=None):
    with ExitStack() as resources:
        peer = PipePeer(resources, on_request, on_notification)
        try:
            yield peer
        finally:
            peer.cleanup()


def request_frame(request_id, method, params=None):
    return {"jsonrpc": "2.0", "id": request_id, "method": method,
            "params": {} if params is None else params}


def outcomes_before_release(*workers):
    deadline = time.monotonic() + PROGRESS
    return [
        (worker.done.wait(max(0, deadline - time.monotonic())), worker.error)
        for worker in workers
    ]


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
