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
from sakshi_acp import platforms, processes, rpc, session
from sakshi_acp.rpc import Connection, RequestTimeout, RpcError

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

    def scripted_command(self, *, initialize=None):
        scenario = self.directory / "scenario.json"
        if initialize is None:
            initialize = {"result": {"protocolVersion": 1}}
        scenario.write_text(json.dumps({"initialize": initialize}), encoding="utf-8")
        return [sys.executable, str(HERE / "fake_agent.py"), str(scenario), str(self.directory / "acp.jsonl")]

    def run(self, action):
        worker = Worker(action)
        self.workers.append(worker)
        worker.thread.start()
        return worker

    def start(self, command, *, run_as=None, ending=None, timeout=None):
        if ending is None:
            ending = sakshi_acp.Ending(input_grace=0.1, term_grace=0.2)
        return self.run(lambda: sakshi_acp.start(
            "codex", command=command, run_as=run_as, ending=ending, timeout=timeout))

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


def test_silent_initialize_times_out_and_reaps_child(launch, monkeypatch, startup_clock):
    log = launch.directory / "acp.jsonl"
    log.touch()

    def wait_after_peer_records_initialize(delay, original_wait, reply):
        deadline = time.monotonic() + WAIT / 2
        while "\n" not in log.read_text(encoding="utf-8"):
            assert time.monotonic() < deadline, "peer did not record initialize"
            time.sleep(0.01)
        return original_wait(delay)

    control_initialize_wait(monkeypatch, wait_after_peer_records_initialize)
    command = launch.scripted_command(initialize={"wait_for_eof": True})
    ending = sakshi_acp.Ending(input_grace=2, term_grace=0.2)
    failed = launch.start(command, timeout=0.05, ending=ending).join()
    assert isinstance(failed.error, sakshi_acp.StartRefused)
    assert failed.error.step == "initialize"
    assert "timed out" in str(failed.error)
    assert launch.process.returncode == 0
    messages = log.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["method"] for line in messages] == ["initialize"]


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), -float("inf"), float("nan")])
def test_invalid_start_timeout_is_refused_before_spawn(launch, monkeypatch, timeout):
    def unexpected_spawn(*args):
        pytest.fail("invalid timeout reached spawn")

    monkeypatch.setattr(session, "spawn", unexpected_spawn)
    failed = launch.start(launch.scripted_command(), timeout=timeout).join()
    assert isinstance(failed.error, ValueError)


def test_failed_timeout_cleanup_can_be_retried(launch, monkeypatch):
    times = iter([10, 11])
    monkeypatch.setattr(session, "monotonic", lambda: next(times))
    child = SimpleNamespace(stdin=SimpleNamespace(close=lambda: None),
                            stdout=SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(session, "spawn", lambda *args: child)
    attempts = []

    def end(shutdown, process, close_input, run_as, ending, *, retry):
        attempts.append((shutdown, process, close_input, run_as, ending, retry))
        if len(attempts) == 1:
            raise sakshi_acp.AgentNotEnded("fixture cleanup failed", retry)

    monkeypatch.setattr(processes.Shutdown, "end", end)
    failed = launch.start(launch.scripted_command(), timeout=1).join()
    assert isinstance(failed.error, sakshi_acp.AgentNotEnded)
    assert isinstance(failed.error.__cause__, RequestTimeout)
    assert "timed out" in str(failed.error.__cause__)
    failed.error.close()
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]
    assert attempts[0][1] is child


@pytest.fixture
def startup_clock(monkeypatch):
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(session, "monotonic", lambda: clock.now)
    monkeypatch.setattr(rpc, "monotonic", lambda: clock.now)
    return clock


def test_expiry_on_child_acquisition_skips_connection(launch, monkeypatch, startup_clock):
    spawn = session.spawn

    def slow_spawn(*args):
        child = spawn(*args)
        startup_clock.now = 10
        return child

    def unexpected_connection(*args, **kwargs):
        pytest.fail("expired startup reached connection setup")

    monkeypatch.setattr(session, "spawn", slow_spawn)
    monkeypatch.setattr(session, "Connection", unexpected_connection)
    failed = launch.start(launch.scripted_command(), timeout=10).join()
    assert isinstance(failed.error, sakshi_acp.StartRefused)
    assert failed.error.step == "initialize"
    assert "timed out" in str(failed.error)
    assert launch.process.returncode is not None


def control_initialize_wait(monkeypatch, wait, *, after_admit=None):
    admit = Connection._admit

    def controlled_admit(connection, message, *, request=None):
        frame = admit(connection, message, request=request)
        if message.get("method") == "initialize":
            request_id, pending = request
            original_wait = pending.done.wait

            def reply(**outcome):
                connection._dispatch({"jsonrpc": "2.0", "id": request_id, **outcome})

            pending.done.wait = lambda delay: wait(delay, original_wait, reply)
            if after_admit is not None:
                after_admit()
        return frame

    monkeypatch.setattr(Connection, "_admit", controlled_admit)


@pytest.mark.parametrize(("admission_time", "remaining"), [(4, 1), (6, 0)])
def test_initialize_wait_spends_one_budget(launch, monkeypatch, startup_clock, admission_time, remaining):
    spawn = session.spawn
    start_workers = Connection.start_workers

    def slow_spawn(*args):
        child = spawn(*args)
        startup_clock.now = 1
        return child

    def slow_setup(connection):
        start_workers(connection)
        startup_clock.now = 2

    def wait(delay, original_wait, reply):
        assert delay == remaining
        reply(result={"protocolVersion": 1})
        return original_wait(delay)

    def finish_admission():
        startup_clock.now = admission_time

    monkeypatch.setattr(session, "spawn", slow_spawn)
    monkeypatch.setattr(Connection, "start_workers", slow_setup)
    control_initialize_wait(monkeypatch, wait, after_admit=finish_admission)
    command = launch.scripted_command(initialize={"wait_for_eof": True})
    with launch.start(command, timeout=5).result() as agent:
        assert agent.info == {"protocolVersion": 1}


def test_large_initialize_budget_caps_each_wait(launch, monkeypatch, startup_clock):
    limit = threading.TIMEOUT_MAX
    delays = []

    def wait(delay, original_wait, reply):
        delays.append(delay)
        if len(delays) == 1:
            startup_clock.now = limit + 1
            return False
        reply(result={"protocolVersion": 1})
        return original_wait(0)

    control_initialize_wait(monkeypatch, wait)
    command = launch.scripted_command(initialize={"wait_for_eof": True})
    with launch.start(command, timeout=limit + 3).result():
        assert delays == [limit, 2]


@pytest.mark.parametrize("refused", [False, True])
def test_completed_initialize_wait_stands_on_late_wakeup(launch, monkeypatch, startup_clock, refused):
    result = {"protocolVersion": 1}
    error = {"code": -123, "message": "initialize rejected"}

    def wait(delay, original_wait, reply):
        assert delay == 1
        if refused:
            reply(error=error)
        else:
            reply(result=result)
        completed = original_wait(0)
        assert completed
        startup_clock.now = 2
        return completed

    control_initialize_wait(monkeypatch, wait)
    command = launch.scripted_command(initialize={"wait_for_eof": True})
    worker = launch.start(command, timeout=1)
    if refused:
        with pytest.raises(sakshi_acp.StartRefused) as failed:
            worker.result()
        assert failed.value.error == error
        assert launch.process.returncode is not None
    else:
        with worker.result() as agent:
            assert agent.info == result


def test_final_initialize_timeout_stands_when_reply_arrives_during_cleanup(
        launch, monkeypatch, startup_clock):
    close_input = Connection.close_input
    replies = []

    def wait(delay, original_wait, reply):
        assert delay == 1
        startup_clock.now = 1
        replies.append((reply, original_wait))
        return False

    def close_with_reply(connection):
        reply, original_wait = replies.pop()
        reply(result={"protocolVersion": 1})
        assert original_wait(0)
        close_input(connection)

    control_initialize_wait(monkeypatch, wait)
    monkeypatch.setattr(Connection, "close_input", close_with_reply)
    command = launch.scripted_command(initialize={"wait_for_eof": True})
    failed = launch.start(command, timeout=1).join()
    assert isinstance(failed.error, sakshi_acp.StartRefused)
    assert failed.error.step == "initialize"
    assert "timed out" in str(failed.error)
    assert not replies
    assert launch.process.returncode is not None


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
