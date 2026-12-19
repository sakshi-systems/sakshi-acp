"""Isolated JSON-RPC cases with a local pipe peer and bounded worker teardown."""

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

from sakshi_acp.rpc import Connection

WAIT = 5
PROGRESS = 1
CASE_TIMEOUT = 20
CHILD_NODE = "SAKSHI_PIPE_CHILD"


def isolated(case):
    """Keep even a permanently blocked stream owner inside one disposable child."""
    @wraps(case)
    def run(*args, **kwargs):
        current = os.environ["PYTEST_CURRENT_TEST"].removesuffix(" (call)")
        _, selection = current.split("::", 1)
        node = f"{Path(case.__code__.co_filename).resolve()}::{selection}"
        marker = f"completed pipe case: {selection}"
        child = os.environ.get(CHILD_NODE)
        if child is not None:
            if child != node:
                pytest.fail("unexpected pipe case in isolated child")
            try:
                return case(*args, **kwargs)
            finally:
                print(f"\n{marker}", flush=True)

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

    def available_bytes(self):
        """Consume buffered bytes and whatever the pipe holds right now."""
        data = bytearray(self.unread)
        self.unread.clear()
        fd = self.input[0]
        while True:
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                break
            if not chunk:
                break
            data.extend(chunk)
        return bytes(data)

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
        threads = [self.connection._reader, self.connection._writer,
                   *(worker.thread for worker in self.workers)]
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
