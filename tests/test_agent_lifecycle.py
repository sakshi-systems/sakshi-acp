"""Lifecycle checks through start, close and ended, with independently owned fixtures."""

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

import sakshi_acp
from sakshi_acp import platforms, processes, session
from sakshi_acp.rpc import Connection, RpcError

HERE = Path(__file__).resolve().parent
WAIT = 15
PENDING = object()

class Worker:
    def __init__(self, action):
        self.outcome = PENDING
        self.error = None

        def run():
            try:
                self.outcome = action()
            except BaseException as exc:
                self.error = exc

        self.thread = threading.Thread(target=run, daemon=True)

    def join(self):
        if self.thread.ident is not None:
            self.thread.join(WAIT)
            assert not self.thread.is_alive(), "fixture worker did not finish"
        return self

    def result(self):
        self.join()
        if self.error is not None:
            raise self.error
        return self.outcome


class Launch:
    def __init__(self, directory, monkeypatch):
        self.directory = directory
        self.process = None
        self.workers = []
        real_spawn = session.spawn
        popen = subprocess.Popen

        def guard_group_dispatch(argv, *args, **kwargs):
            if "/bin/kill" in argv:
                pytest.fail("unexpected group signal dispatch")
            return popen(argv, *args, **kwargs)

        def retain_spawn(*args, **kwargs):
            self.process = real_spawn(*args, **kwargs)
            return self.process

        monkeypatch.setattr(processes.subprocess, "Popen", guard_group_dispatch)
        monkeypatch.setattr(session, "spawn", retain_spawn)

    def scripted_command(self):
        scenario = self.directory / "scenario.json"
        scenario.write_text(json.dumps({"initialize": {"result": {"protocolVersion": 1}}}),
                            encoding="utf-8")
        return [sys.executable, str(HERE / "fake_agent.py"), str(scenario), str(self.directory / "acp.jsonl")]

    def run(self, action):
        worker = Worker(action)
        self.workers.append(worker)
        worker.thread.start()
        return worker

    def start(self, command, *, run_as=None, ending=None):
        if ending is None:
            ending = sakshi_acp.Ending(input_grace=0.1, term_grace=0.2)
        return self.run(lambda: sakshi_acp.start("codex", command=command, run_as=run_as, ending=ending))

    def cleanup(self):
        if self.process is not None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        for worker in self.workers:
            worker.join()
        if self.process is not None:
            self.process.stdout.close()


@pytest.fixture
def launch(tmp_path, monkeypatch):
    owner = Launch(tmp_path, monkeypatch)
    try:
        yield owner
    finally:
        owner.cleanup()


@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "wrapped"])
def test_interrupted_initialization_reaps_started_child(launch, monkeypatch, wrapped):
    interrupt = KeyboardInterrupt("interrupted initialize")

    def request(connection, method, *args, **kwargs):
        assert method == "initialize"
        raise interrupt

    monkeypatch.setattr(Connection, "request", request)
    prefix = sakshi_acp.RunAs(("env", "-i"), os.defpath, str(launch.directory)) if wrapped else None
    failed = launch.start(launch.scripted_command(), run_as=prefix).join()
    assert failed.error is interrupt
    assert launch.process.returncode is not None


class HeldShutdown:
    def __init__(self, fail_first):
        self.error = RuntimeError("first close attempt failed") if fail_first else None
        self.entered = [threading.Event(), threading.Event()]
        self.release = [threading.Event(), threading.Event()]
        self.attempts = 0
        self.agent = None

    def end(self, *args, **kwargs):
        attempt = self.attempts
        self.attempts += 1
        assert attempt < len(self.entered), "unexpected close attempt"
        self.entered[attempt].set()
        assert self.release[attempt].wait(WAIT), "close attempt was never released"
        if attempt == 0 and self.error is not None:
            raise self.error
        self.agent.connection.close_input()
        self.agent.process.wait(timeout=3)


class ObservedLock:
    def __init__(self, lock):
        self.lock = lock
        self.waiter = None
        self.attempted = threading.Event()
        self.contended = None
        self.unbounded = None

    def acquire(self, blocking=True, timeout=-1):
        if threading.current_thread() is self.waiter and not self.attempted.is_set():
            self.contended = self.lock.locked()
            self.unbounded = bool(blocking) and timeout == -1
            self.attempted.set()
        return self.lock.acquire(blocking, timeout)

    def release(self):
        self.lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


@pytest.mark.parametrize("fail_first", [False, True], ids=["success", "retry"])
def test_concurrent_close_waits_for_the_active_attempt(launch, fail_first):
    ending = HeldShutdown(fail_first)
    agent = launch.start(launch.scripted_command()).result()
    agent._shutdown = ending
    ending.agent = agent
    lock = ObservedLock(agent._end_lock)
    agent._end_lock = lock

    def close_as_waiter():
        lock.waiter = threading.current_thread()
        agent.close()

    first = launch.run(agent.close)
    second = None
    try:
        assert ending.entered[0].wait(WAIT), "first close did not reach ending"
        second = launch.run(close_as_waiter)
        assert lock.attempted.wait(WAIT), "second close did not reach the lock"
        assert lock.unbounded, "second close must request an unbounded blocking acquisition"
        assert lock.contended, "second close found the lock free while ending was in progress"
        assert not agent.ended
        assert first.outcome is second.outcome is PENDING
        assert ending.attempts == 1

        ending.release[0].set()
        if fail_first:
            assert first.join().error is ending.error
            assert ending.entered[1].wait(WAIT), "waiting caller did not retry the failed close"
            assert ending.attempts == 2
            assert not agent.ended
            assert second.outcome is PENDING
            ending.release[1].set()
        else:
            assert first.result() is None
        assert second.result() is None
        assert agent.ended
        expected_attempts = 2 if fail_first else 1
        assert ending.attempts == expected_attempts
        assert launch.run(agent.close).result() is None
        assert ending.attempts == expected_attempts
    finally:
        for gate in ending.release:
            gate.set()
        first.join()
        if second is not None:
            second.join()


def test_unsupported_platform_is_refused_before_spawn(launch, monkeypatch):
    monkeypatch.setattr(platforms, "sys", SimpleNamespace(platform="unsupported"))
    failed = launch.start(launch.scripted_command()).join()
    assert isinstance(failed.error, sakshi_acp.types.UnsupportedPlatform)
    assert failed.error.platform == "unsupported"
    assert launch.process is None


def test_connection_construction_error_is_propagated_unchanged(launch, monkeypatch):
    error = RpcError(-1, "connection construction failed")

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(session, "Connection", fail)
    failed = launch.start(launch.scripted_command()).join()
    assert failed.error is error
    assert launch.process.returncode is not None
    assert launch.process.stdin.closed
    assert launch.process.stdout.closed


def test_initialization_refusal_is_translated_after_reaping(launch):
    command = launch.scripted_command()
    error = {"code": -123, "message": "initialize rejected", "data": {"fixture": True}}
    (launch.directory / "scenario.json").write_text(json.dumps({"initialize": {"error": error}}), encoding="utf-8")
    failed = launch.start(command).join()
    assert isinstance(failed.error, sakshi_acp.StartRefused)
    assert failed.error.step == "initialize"
    assert failed.error.error == error
    assert launch.process.returncode is not None


def test_spawn_preserves_creation_failure(launch):
    failed = launch.start([str(launch.directory / "missing")]).join()
    assert isinstance(failed.error, FileNotFoundError)
    assert launch.process is None


def test_reader_closes_stdout_after_agent_close(launch):
    agent = launch.start(launch.scripted_command()).result()
    agent.close()
    agent.connection._reader.join(WAIT)
    assert not agent.connection._reader.is_alive()
    assert agent.process.stdout.closed


def test_reader_wakes_pending_request_before_closing_stdout(launch):
    from sakshi_acp.rpc import ConnectionClosed

    eof = threading.Event()
    closing = threading.Event()
    release = threading.Event()

    class Output:
        def __iter__(self):
            assert eof.wait(WAIT)
            return iter(())

        def close(self):
            closing.set()
            release.wait(WAIT)

    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb", buffering=0) as wire, os.fdopen(write_fd, "w") as stdin:
        process = SimpleNamespace(stdout=Output(), stdin=stdin)
        connection = Connection(process, None, None)
        try:
            waiter = launch.run(lambda: connection.request("initialize", {}))
            sent = bytearray()
            deadline = time.monotonic() + WAIT
            while not sent.endswith(b"\n"):
                assert select.select([wire], [], [], max(0, deadline - time.monotonic()))[0]
                chunk = wire.read(4096)
                assert chunk and time.monotonic() < deadline
                sent.extend(chunk)
            assert json.loads(sent)["method"] == "initialize"
            eof.set()
            assert closing.wait(WAIT)
            waiter.thread.join(2)
            assert not waiter.thread.is_alive()
            assert isinstance(waiter.error, ConnectionClosed)
        finally:
            eof.set()
            release.set()
            connection._reader.join(WAIT)
            connection._writer.join(WAIT)
            assert not connection._reader.is_alive() and not connection._writer.is_alive()


def test_cleanup_retries_stdout_close_without_admitting_a_delayed_reader(launch, monkeypatch):
    startup_error = RuntimeError("reader startup failed")
    close_error = OSError("stdout close failed")
    release = threading.Event()
    reader_threads = []
    streams = []
    closes = []
    reads = []
    original_start = threading.Thread.start
    original_read = Connection._read

    def read(connection):
        assert release.wait(WAIT)
        original_read(connection)

    def start(thread):
        if thread.name != "acp-reader":
            return original_start(thread)
        stream = launch.process.stdout
        streams.append(stream)

        class Output:
            def __iter__(self):
                reads.append(threading.current_thread())
                return iter(stream)

            def close(self):
                closes.append(threading.current_thread())
                if len(closes) == 1:
                    raise close_error
                stream.close()

        launch.process.stdout = Output()
        reader_threads.append(thread)
        original_start(thread)
        raise startup_error

    monkeypatch.setattr(Connection, "_read", read)
    monkeypatch.setattr(threading.Thread, "start", start)
    try:
        failed = launch.start(launch.scripted_command()).join()
        stream, = streams
        assert isinstance(failed.error, sakshi_acp.AgentNotEnded)
        assert failed.error.__cause__ is startup_error
        assert "stdout close failed" in str(failed.error)
        assert not stream.closed
        assert launch.process.returncode is not None
        release.set()
        reader_threads[0].join(WAIT)
        assert not reader_threads[0].is_alive()
        assert not reads
        assert closes == [failed.thread]

        failed.error.close()
        assert stream.closed
        assert closes == [failed.thread, threading.current_thread()]
    finally:
        release.set()
        for thread in reader_threads:
            thread.join(WAIT)
        if streams:
            launch.process.stdout = streams[0]


@pytest.mark.parametrize("worker_name", ["acp-writer", "acp-reader"])
def test_worker_start_failure_ends_owned_connection(launch, monkeypatch, worker_name):
    error = RuntimeError("worker startup failed")
    connections = []
    original_start = threading.Thread.start
    start_workers = Connection.start_workers

    def start(connection):
        connections.append(connection)
        start_workers(connection)

    def start_thread(thread):
        if thread.name == worker_name:
            raise error
        original_start(thread)

    monkeypatch.setattr(Connection, "start_workers", start)
    monkeypatch.setattr(threading.Thread, "start", start_thread)
    try:
        failed = launch.start(launch.scripted_command()).join()
        assert failed.error is error
        connection, = connections
        assert connection.closed
        assert launch.process.returncode is not None
        assert launch.process.stdin.closed and launch.process.stdout.closed
    finally:
        for connection in connections:
            if connection._writer.ident is not None:
                connection._writer.join(WAIT)
                assert not connection._writer.is_alive()


def test_startup_cleanup_retries_interrupted_input_close(launch, monkeypatch):
    startup_error = RuntimeError("writer startup failed")
    close_interrupt = KeyboardInterrupt("stdin close interrupted")
    original_start = threading.Thread.start
    attempts = []

    def start_thread(thread):
        if thread.name != "acp-writer":
            return original_start(thread)
        stdin = launch.process.stdin
        close = stdin.close

        def interrupt_once():
            attempts.append(None)
            if len(attempts) == 1:
                raise close_interrupt
            close()

        monkeypatch.setattr(stdin, "close", interrupt_once)
        raise startup_error

    monkeypatch.setattr(threading.Thread, "start", start_thread)
    failed = launch.start(launch.scripted_command()).join()
    assert isinstance(failed.error, sakshi_acp.AgentNotEnded)
    assert failed.error.__cause__ is startup_error
    assert "stdin close interrupted" in str(failed.error)
    assert not launch.process.stdin.closed

    failed.error.close()
    assert len(attempts) == 2
    assert launch.process.returncode is not None
    assert launch.process.stdin.closed and launch.process.stdout.closed
