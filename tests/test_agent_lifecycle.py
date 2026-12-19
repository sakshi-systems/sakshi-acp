"""Lifecycle checks through start, close and ended, with independently owned fixtures."""

from dataclasses import replace
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import sakshi_acp
from sakshi_acp import processes, session
from sakshi_acp.platforms import process_reader
from sakshi_acp.rpc import Connection, RpcError

HERE = Path(__file__).resolve().parent
WAIT = 15
CONFIRMATION_TIMEOUT = 5
SCHEDULING_MARGIN = 1
PENDING = object()

FIXTURE_PROGRAM = """
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

directory = Path(sys.argv[1])
sys.path.insert(0, sys.argv[2])
from sakshi_acp.platforms import process_reader

mode, *args = sys.argv[3:]
release = directory / "release"


def publish(name, value):
    temporary = directory / (name + ".tmp")
    temporary.write_text(value, encoding="utf-8")
    temporary.replace(directory / name)


def report_and_read(mode):
    partial = mode == "partial"
    pid = str(os.getpid()).encode("ascii")
    if mode == "fragmented":
        for byte in pid + b"\\n":
            os.write(1, bytes([byte]))
            time.sleep(0.02)
    elif mode == "raw":
        os.write(1, bytes.fromhex(args[0]))
    elif mode == "unrelated":
        os.write(1, str(os.getppid()).encode("ascii") + b"\\n")
    else:
        os.write(1, pid if partial else pid + b"\\n")
    received = bytearray()
    deadline = time.monotonic() + 10
    while not release.exists() and time.monotonic() < deadline:
        if mode == "trailing" and (directory / "send-trailing").exists():
            if not (directory / "trailing-sent").exists():
                os.write(1, b"unexpected")
                publish("trailing-sent", "")
        if select.select([0], [], [], 0.05)[0]:
            byte = os.read(0, 1)
            received.extend(byte)
            if not byte and partial:
                publish("input-closed-at", str(time.monotonic()))
            if byte in (b"", b"\\n"):
                break
    else:
        publish("wire-deadline", "report did not finish")
    (directory / "wire").write_bytes(received)
    if mode in ("report", "fragmented", "trailing") and received == b"go\\n":
        agent, scenario, log, *_ = args
        os.execv(sys.executable, [sys.executable, agent, scenario, log])


def wait_for_agent():
    child = None

    def relay_term(signum, frame):
        if child is not None:
            child.send_signal(signal.SIGTERM)

    signal.signal(signal.SIGTERM, relay_term)
    child = subprocess.Popen(args)
    reader = process_reader()
    identity = None
    try:
        candidate = reader.read(child.pid)
        if candidate is None or candidate.pid <= 1 or candidate.parent != os.getpid():
            raise SystemExit("could not verify the wrapper's child")
        identity = candidate
        publish("child", json.dumps([identity.pid, identity.started]))
        deadline = time.monotonic() + 45
        while child.poll() is None and not release.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        if identity is not None and child.poll() is None and reader.read(child.pid) == identity:
            child.kill()
        child.wait(timeout=3)


def targeted_kill():
    pid, started = json.loads((directory / "child").read_text(encoding="utf-8"))
    if pid <= 1 or args != ["/bin/kill", "-KILL", str(pid)]:
        raise SystemExit("expected a single positive child PID")
    reader = process_reader()
    record = reader.read(pid)
    if record is None or record.started != started:
        raise SystemExit("target is no longer the recorded child")
    attempts = directory / "kills"
    first = not attempts.exists()
    with attempts.open("a", encoding="utf-8") as log:
        log.write(f"{pid}\\n")
    if first and (directory / "reject-first-kill").exists():
        sys.exit(1)
    if reader.read(pid) != record:
        raise SystemExit("target changed before signaling")
    os.kill(pid, signal.SIGKILL)


if mode in ("report", "partial", "raw", "fragmented", "trailing", "unrelated"):
    report_and_read(mode)
elif mode == "hung":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    publish("ready", str(os.getpid()))
    deadline = time.monotonic() + 45
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
elif mode == "wrapper":
    if args and args[0] == "/bin/kill":
        targeted_kill()
    else:
        if not args or args[0] != "env":
            raise SystemExit("expected a launch or a targeted kill")
        wait_for_agent()
else:
    raise AssertionError(mode)
"""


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


def wait_for(predicate, description):
    deadline = time.monotonic() + WAIT
    while not predicate():
        assert time.monotonic() < deadline, description
        time.sleep(0.01)


class Launch:
    def __init__(self, directory, monkeypatch):
        self.directory = directory
        self.script = directory / "fixture.py"
        self.script.write_text(FIXTURE_PROGRAM, encoding="utf-8")
        self.reader = process_reader()
        self.process = None
        self.spawned_at = None
        self.spawn_lock = threading.Lock()
        self.cleaning_up = False
        self.records = {}
        self.workers = []

        real_spawn = session.spawn

        def retain_spawn(*args, **kwargs):
            with self.spawn_lock:
                if self.cleaning_up:
                    raise RuntimeError("fixture teardown already started")
            process = real_spawn(*args, **kwargs)
            spawned_at = time.monotonic()
            with self.spawn_lock:
                if not self.cleaning_up:
                    self.process = process
                    self.spawned_at = spawned_at
                    self.remember(process.pid, parent=os.getpid())
                    return process

            # Teardown has already taken ownership of any registered launch.
            try:
                self.remember(process.pid, parent=os.getpid())
            finally:
                try:
                    self.stop_process(process)
                finally:
                    process.stdout.close()
            raise RuntimeError("fixture spawned during teardown")

        monkeypatch.setattr(session, "spawn", retain_spawn)
        real_kill_agent = processes._kill_agent

        def guarded_kill_agent(pid, run_as):
            if run_as is not None:
                self.remember_wrapper_child()
            assert pid > 1 and pid in self.records and self.alive(self.records[pid])
            real_kill_agent(pid, run_as)

        monkeypatch.setattr(processes, "_kill_agent", guarded_kill_agent)

    def remember(self, pid, *, parent):
        if pid <= 1:
            raise AssertionError(f"invalid fixture PID {pid}")
        record = self.reader.read(pid)
        if record is None or record.parent != parent:
            raise AssertionError(f"unverified fixture PID {pid}")
        self.records[pid] = record
        return record

    def alive(self, record):
        return self.reader.read(record.pid) == record

    def program(self, mode):
        return [sys.executable, str(self.script), str(self.directory), str(HERE.parent / "src"), mode]

    def prefix(self, mode, *args):
        return sakshi_acp.RunAs(prefix=(*self.program(mode), *args),
                                path=os.defpath, start_dir=str(self.directory))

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

    def remember_wrapper_child(self):
        report = self.directory / "child"
        if report.exists():
            pid, started = json.loads(report.read_text(encoding="utf-8"))
            if pid <= 1:
                raise AssertionError(f"invalid wrapper child PID {pid}")
            record = self.reader.read(pid)
            if record is not None and record.started == started:
                self.records.setdefault(pid, record)

    def stop_process(self, process):
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            # Give a waiting wrapper a chance to reap its child before stopping it.
            self.remember_wrapper_child()
            for record in self.records.copy().values():
                if record.pid != process.pid:
                    self.kill(record)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                if process.pid in self.records:
                    self.kill(self.records[process.pid])
                process.wait(timeout=3)
        self.remember_wrapper_child()
        for record in self.records.copy().values():
            self.kill(record)

    def cleanup(self):
        (self.directory / "release").touch()
        with self.spawn_lock:
            self.cleaning_up = True
            process = self.process
        try:
            if process is not None:
                self.stop_process(process)
        finally:
            try:
                for worker in self.workers:
                    worker.join()
            finally:
                if process is not None:
                    process.stdout.close()
        for record in self.records.values():
            wait_for(lambda: not self.alive(record), f"fixture PID {record.pid} survived teardown")

    def kill(self, record):
        if record.pid <= 1:
            raise AssertionError(f"invalid signal target {record.pid}")
        if self.alive(record):
            try:
                os.kill(record.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.fixture
def launch(tmp_path, monkeypatch):
    owner = Launch(tmp_path, monkeypatch)
    try:
        yield owner
    finally:
        owner.cleanup()


def test_prefix_acknowledgment_precedes_acp(launch):
    command = launch.scripted_command()
    prefix = launch.prefix("report", *command[1:])

    started = launch.start(command, run_as=prefix).join()
    assert not (launch.directory / "wire-deadline").exists(), "fixture deadline expired"
    assert (launch.directory / "wire").read_bytes() == b"go\n", "first line sent to the launch shell"
    started.result()
    first_request = (launch.directory / "acp.jsonl").read_text(encoding="utf-8").splitlines()[0]
    assert json.loads(first_request)["method"] == "initialize"


def test_partial_pid_report_receives_neither_acknowledgment_nor_acp(launch):
    command = launch.scripted_command()
    started = launch.start(command, run_as=launch.prefix("partial")).join()
    reaped = launch.process.returncode is not None

    assert not (launch.directory / "wire-deadline").exists(), "fixture deadline expired"
    assert (launch.directory / "wire").read_bytes() == b"", "input sent after an incomplete PID report"
    assert isinstance(started.error, sakshi_acp.StartRefused)
    assert started.error.step == "launch"
    closed_at = float((launch.directory / "input-closed-at").read_text(encoding="utf-8"))
    elapsed = closed_at - launch.spawned_at
    # EOF observes refusal before reaping, with room for scheduling the fixture.
    assert elapsed <= CONFIRMATION_TIMEOUT + SCHEDULING_MARGIN, (
        f"prefix input stayed open for {elapsed:.2f}s after spawn"
    )
    assert reaped, "start returned before reaping the refused launch"
    assert not (launch.directory / "acp.jsonl").exists()


def interrupt_initialization(launch, monkeypatch, *, wrapped):
    interrupt = KeyboardInterrupt("interrupted initialize")
    observed = {}
    real_request = Connection.request

    def request(connection, method, *args, **kwargs):
        if method != "initialize":
            return real_request(connection, method, *args, **kwargs)
        ready = launch.directory / "ready"
        wait_for(ready.exists, "hung agent did not become ready")
        pid = int(ready.read_text(encoding="utf-8"))
        parent = launch.process.pid if wrapped else os.getpid()
        observed["agent"] = launch.remember(pid, parent=parent)
        if wrapped:
            wait_for((launch.directory / "child").exists, "wrapper did not record its child")
            assert pid != launch.process.pid
        else:
            assert pid == launch.process.pid
        raise interrupt

    monkeypatch.setattr(Connection, "request", request)
    prefix = launch.prefix("wrapper") if wrapped else None
    failed = launch.start(launch.program("hung"), run_as=prefix).join()
    if "agent" not in observed and failed.error is not None:
        raise failed.error
    return failed, interrupt, observed["agent"]


@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "wrapped"])
def test_interrupted_initialization_ends_the_actual_agent(launch, monkeypatch, wrapped):
    failed, interrupt, identity = interrupt_initialization(launch, monkeypatch, wrapped=wrapped)
    survived = launch.alive(identity)

    assert failed.error is interrupt, "start did not propagate the original interrupt"
    assert not survived, f"agent PID {identity.pid} survived interrupted initialization"


def test_failed_start_cleanup_can_be_retried(launch, monkeypatch):
    (launch.directory / "reject-first-kill").touch()
    failed, interrupt, identity = interrupt_initialization(launch, monkeypatch, wrapped=True)
    kills = launch.directory / "kills"
    first_targets = kills.read_text(encoding="utf-8").splitlines() if kills.exists() else []
    survived = launch.alive(identity)

    assert first_targets == [str(identity.pid)], "failed start did not attempt to kill the recorded agent"
    assert failed.error is not None
    assert survived, "the original identity must still exist after the rejected kill"
    assert isinstance(failed.error, sakshi_acp.AgentNotEnded)
    assert failed.error.__cause__ is interrupt

    launch.run(failed.error.close).result()
    assert kills.read_text(encoding="utf-8").splitlines() == [str(identity.pid)] * 2
    assert not launch.alive(identity), f"agent PID {identity.pid} survived the cleanup retry"


class HeldEnding:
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
    ending = HeldEnding(fail_first)
    agent = launch.start(launch.scripted_command(), ending=ending).result()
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


def test_fragmented_pid_report(launch):
    command = launch.scripted_command()
    agent = launch.start(command, run_as=launch.prefix("fragmented", *command[1:])).result()
    assert agent.process_record == launch.records[agent.process.pid]
    assert (launch.directory / "wire").read_bytes() == b"go\n"
    agent.close()


@pytest.mark.parametrize("report", [b"+123\n", b"12 3\n", b"123\r\n", b"\xff\n",
                                    b"\n", b"0\n", b"12345678901", b"0\0\n"])
def test_malformed_report_is_refused_without_waiting_for_the_deadline(launch, report):
    failed = launch.start(launch.scripted_command(), run_as=launch.prefix("raw", report.hex())).join()
    assert isinstance(failed.error, sakshi_acp.StartRefused)
    assert failed.error.step == "launch"
    assert "invalid PID" in str(failed.error)
    assert time.monotonic() - launch.spawned_at < CONFIRMATION_TIMEOUT
    assert (launch.directory / "wire").read_bytes() == b""
    assert launch.process.returncode is not None


def test_unrelated_pid_is_refused(launch):
    failed = launch.start(launch.scripted_command(), run_as=launch.prefix("unrelated")).join()
    assert isinstance(failed.error, sakshi_acp.StartRefused)
    assert "sole direct child" in str(failed.error)
    assert (launch.directory / "wire").read_bytes() == b""


def intercept_launch_read(launch, monkeypatch, hook, *, children=None):
    def read(pid):
        record = launch.reader.read(pid)
        hook(record)
        return record

    reader = SimpleNamespace(read=read, children=children or launch.reader.children)
    monkeypatch.setattr(session, "process_reader", lambda: reader)


def test_trailing_bytes_arriving_during_verification_are_refused(launch, monkeypatch):
    command = launch.scripted_command()

    def report_trailing(record):
        (launch.directory / "send-trailing").touch()
        wait_for((launch.directory / "trailing-sent").exists, "prefix did not send trailing bytes")

    intercept_launch_read(launch, monkeypatch, report_trailing)
    failed = launch.start(command, run_as=launch.prefix("trailing", *command[1:])).join()
    assert isinstance(failed.error, sakshi_acp.StartRefused)
    assert "unexpected bytes" in str(failed.error)
    assert (launch.directory / "wire").read_bytes() == b""


def test_expiry_during_identity_lookup_withholds_acknowledgment(launch, monkeypatch):
    command = launch.scripted_command()
    offset = 0

    def expire(record):
        nonlocal offset
        offset = CONFIRMATION_TIMEOUT + 1

    monkeypatch.setattr(processes, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + offset))
    intercept_launch_read(launch, monkeypatch, expire)
    failed = launch.start(command, run_as=launch.prefix("report", *command[1:])).join()
    assert isinstance(failed.error, sakshi_acp.StartRefused)
    assert "timed out" in str(failed.error)
    assert (launch.directory / "wire").read_bytes() == b""


@pytest.mark.parametrize("topology", ["monitor", "multiple", "wrong-parent"])
def test_incompatible_reported_child_topology_is_refused(launch, monkeypatch, topology):
    reported_pid = 12345

    def children(pid):
        wrapper = launch.records[pid]
        child = replace(wrapper, parent=pid, pid=reported_pid)
        monitor = replace(child, pid=12346)
        return {
            "monitor": [monitor],
            "multiple": [monitor, child],
            "wrong-parent": [replace(child, parent=monitor.pid)],
        }[topology]

    intercept_launch_read(launch, monkeypatch, lambda record: None, children=children)
    report = f"{reported_pid}\n".encode("ascii")
    failed = launch.start(launch.scripted_command(), run_as=launch.prefix("raw", report.hex())).join()
    assert isinstance(failed.error, sakshi_acp.StartRefused)
    assert "sole direct child" in str(failed.error)
    assert (launch.directory / "wire").read_bytes() == b""


def test_wrapper_exit_during_identity_lookup_is_refused(launch, monkeypatch):
    command = launch.scripted_command()

    def stop_wrapper(record):
        (launch.directory / "release").touch()
        launch.process.wait(timeout=3)

    intercept_launch_read(launch, monkeypatch, stop_wrapper)
    failed = launch.start(command, run_as=launch.prefix("report", *command[1:])).join()
    assert isinstance(failed.error, sakshi_acp.StartRefused)
    assert "no live identity" in str(failed.error)
    assert (launch.directory / "wire").read_bytes() == b""


def test_unsupported_platform_is_refused_before_spawn(launch, monkeypatch):
    error = sakshi_acp.types.UnsupportedPlatform("unsupported")

    def unavailable():
        raise error

    monkeypatch.setattr(session, "process_reader", unavailable)
    failed = launch.start(launch.scripted_command()).join()
    assert failed.error is error
    assert launch.process is None


def test_unverified_launch_retains_handle_for_cleanup_retry(launch, monkeypatch):
    command = launch.scripted_command()
    real_stop = session.stop_unverified_launch
    stopped = []

    def stop(process, *args):
        stopped.append(process)
        if len(stopped) == 1:
            raise RuntimeError("unverified cleanup failed")
        real_stop(process, *args)

    monkeypatch.setattr(session, "stop_unverified_launch", stop)
    failed = launch.start(command, run_as=launch.prefix("raw", b"invalid\n".hex())).join()
    assert isinstance(failed.error, sakshi_acp.AgentNotEnded)
    assert isinstance(failed.error.__cause__, sakshi_acp.StartRefused)
    assert "unverified cleanup failed" in str(failed.error)
    failed.error.close()
    assert stopped == [launch.process, launch.process]
    assert launch.process.returncode is not None
    assert (launch.directory / "wire").read_bytes() == b""


def test_interrupted_acknowledgment_uses_recorded_cleanup(launch, monkeypatch):
    command = launch.scripted_command()
    interrupt = KeyboardInterrupt("interrupted acknowledgment")
    real_write = os.write
    records = []

    class InterruptWrite:
        def __getattr__(self, name):
            return getattr(os, name)

        def write(self, fd, data):
            assert not os.get_blocking(fd)
            assert data == b"go\n"
            assert real_write(fd, data) == len(data)
            raise interrupt

    class ObserveEnding(sakshi_acp.Ending):
        def end(self, process, close_input, run_as, reader, record, *, retry):
            assert os.get_blocking(process.stdin.fileno())
            records.append(record)
            super().end(process, close_input, run_as, reader, record, retry=retry)

    monkeypatch.setattr(processes, "os", InterruptWrite())
    failed = launch.start(command, run_as=launch.prefix("report", *command[1:]),
                          ending=ObserveEnding(0.3, 0.3)).join()
    assert failed.error is interrupt
    assert records == [launch.records[launch.process.pid]]
    assert not launch.alive(records[0])
    assert (launch.directory / "wire").read_bytes() == b"go\n"
    log = launch.directory / "acp.jsonl"
    assert not log.exists() or not log.read_bytes()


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


@pytest.mark.parametrize("retry_cleanup", [False, True])
def test_interrupt_after_spawn_retains_the_process_handle(launch, monkeypatch, retry_cleanup):
    retained_spawn = session.spawn
    stop_unverified = session.stop_unverified_launch
    interrupt = KeyboardInterrupt("interrupted at the spawn handoff")
    attempts = []

    def interrupt_after_spawn(*args, **kwargs):
        process = retained_spawn(*args, **kwargs)
        wait_for((launch.directory / "ready").exists, "hung agent did not become ready")
        assert launch.alive(launch.records[process.pid])
        raise interrupt

    def stop(process, *args):
        attempts.append(process)
        if retry_cleanup and len(attempts) == 1:
            raise RuntimeError("first cleanup failed")
        stop_unverified(process, *args)

    monkeypatch.setattr(session, "spawn", interrupt_after_spawn)
    monkeypatch.setattr(session, "stop_unverified_launch", stop)
    failed = launch.start(launch.program("hung")).join()
    process = launch.process
    assert attempts == [process]
    if retry_cleanup:
        assert isinstance(failed.error, sakshi_acp.AgentNotEnded)
        assert failed.error.__cause__ is interrupt
        assert launch.alive(launch.records[process.pid])
        failed.error.close()
        assert attempts == [process, process]
    else:
        assert failed.error is interrupt
    assert process.returncode is not None
    assert process.stdin.closed and process.stdout.closed
    assert not launch.alive(launch.records[process.pid])


def test_process_record_cannot_be_replaced_or_cleared(launch):
    agent = launch.start(launch.scripted_command()).result()
    record = agent.process_record
    replacement = replace(record, started=record.started + 1)

    for value in (replacement, None):
        with pytest.raises(AttributeError):
            agent.process_record = value
        assert agent.process_record is record

    agent.close()
    assert agent.process_record is record
    assert agent.ended
    assert not launch.alive(record)


def test_interrupt_before_launch_claim_cancels_late_worker(launch, monkeypatch):
    interrupt = KeyboardInterrupt()
    delayed = []

    class DelayedThread:
        def __init__(self, *, target, name):
            delayed.append(target)

        def start(self):
            raise interrupt

    monkeypatch.setattr(processes, "threading", SimpleNamespace(Thread=DelayedThread))
    calls = []
    monkeypatch.setattr(processes, "subprocess", SimpleNamespace(
        Popen=lambda *a, **kw: calls.append(a), PIPE=-1, DEVNULL=-3))
    failed = launch.start(launch.scripted_command()).join()
    assert failed.error is interrupt
    delayed.pop()()
    assert not calls


@pytest.mark.parametrize("retry", [False, True])
def test_interrupt_during_creation_waits_for_publication(launch, monkeypatch, retry):
    interrupt = KeyboardInterrupt()
    created = threading.Event()
    publish = threading.Event()
    children = []
    original_stop = session.stop_unverified_launch
    attempts = []

    class InterruptedLaunch(session.Future):
        def set_result(self, child):
            children.append(child)
            created.set()
            publish.wait(WAIT)
            super().set_result(child)

        def result(self, *args, **kwargs):
            if not self.done():
                assert created.wait(WAIT)
                raise interrupt
            return super().result(*args, **kwargs)

        def cancel(self):
            cancelled = super().cancel()
            publish.set()
            return cancelled

    def stop(child, *args):
        attempts.append(child)
        if retry and len(attempts) == 1:
            raise RuntimeError("retry cleanup")
        original_stop(child, *args)

    monkeypatch.setattr(session, "Future", InterruptedLaunch)
    monkeypatch.setattr(session, "stop_unverified_launch", stop)
    try:
        failed = launch.start(launch.scripted_command()).join()
        child, = children
        assert attempts == [child]
        if retry:
            assert isinstance(failed.error, sakshi_acp.AgentNotEnded)
            assert failed.error.__cause__ is interrupt
            failed.error.close()
            assert attempts == [child, child]
        else:
            assert failed.error is interrupt
        assert child.returncode is not None
        assert child.stdin.closed and child.stdout.closed
    finally:
        publish.set()
        for child in children:
            child.stdin.close()
            child.wait(timeout=WAIT)
            child.stdout.close()


def test_launch_worker_preserves_creation_failure(launch):
    failed = launch.start([str(launch.directory / "missing")]).join()
    assert isinstance(failed.error, FileNotFoundError)
    assert launch.process is None


def test_reader_closes_stdout_after_agent_close(launch):
    agent = launch.start(launch.scripted_command()).result()
    agent.close()
    agent.connection._reader.join(WAIT)
    assert not agent.connection._reader.is_alive()
    assert agent.process.stdout.closed


@pytest.mark.parametrize("reader_first", [False, True])
def test_interrupt_at_reader_start_has_one_stdout_owner(launch, monkeypatch, reader_first):
    interrupt = KeyboardInterrupt()
    started_reading = threading.Event()
    release = threading.Event()
    closes = []
    threads = []
    streams = []
    original_start = threading.Thread.start
    original_read = Connection._read

    def read(connection):
        if not reader_first:
            release.wait(WAIT)
        original_read(connection)

    def start(thread):
        if thread.name != "acp-reader":
            return original_start(thread)
        stream = launch.process.stdout
        streams.append(stream)

        class Output:
            def __iter__(self):
                started_reading.set()
                return iter(stream)

            def close(self):
                closes.append(threading.current_thread())
                stream.close()

        launch.process.stdout = Output()
        threads.append(thread)
        original_start(thread)
        if reader_first:
            assert started_reading.wait(WAIT)
        raise interrupt

    monkeypatch.setattr(Connection, "_read", read)
    monkeypatch.setattr(threading.Thread, "start", start)
    try:
        failed = launch.start(launch.scripted_command()).join()
        assert failed.error is interrupt
    finally:
        release.set()
        for thread in threads:
            thread.join(WAIT)
        if streams:
            launch.process.stdout = streams[0]
    assert closes == [threads[0] if reader_first else failed.thread]
    assert streams[0].closed
    assert started_reading.is_set() == reader_first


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


@pytest.mark.parametrize("method", ["exception", "result"])
def test_second_interrupt_while_recovering_launch_handle(launch, monkeypatch, method):
    first = KeyboardInterrupt("spawn handoff interrupted")
    second = KeyboardInterrupt("launch recovery interrupted")
    spawn = session.spawn
    injections = []

    class InterruptedRecovery(session.Future):
        def exception(self, *args, **kwargs):
            if method == "exception" and launch.process is not None and not injections:
                injections.append(second)
                raise second
            return super().exception(*args, **kwargs)

        def result(self, *args, **kwargs):
            if method == "result" and launch.process is not None and not injections:
                injections.append(second)
                raise second
            return super().result(*args, **kwargs)

    def interrupt_after_publication(*args, **kwargs):
        process = spawn(*args, **kwargs)
        assert launch.alive(launch.records[process.pid])
        raise first

    monkeypatch.setattr(session, "Future", InterruptedRecovery)
    monkeypatch.setattr(session, "spawn", interrupt_after_publication)
    failed = launch.start(launch.program("hung")).join()
    assert injections == [second]
    assert failed.error is first
    assert launch.process.returncode is not None
    assert launch.process.stdin.closed and launch.process.stdout.closed
    assert not launch.alive(launch.records[launch.process.pid])


def test_cleanup_retries_stdout_close_without_admitting_a_delayed_reader(launch, monkeypatch):
    startup_interrupt = KeyboardInterrupt("reader startup interrupted")
    close_interrupt = KeyboardInterrupt("stdout close interrupted")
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
                    raise close_interrupt
                stream.close()

        launch.process.stdout = Output()
        reader_threads.append(thread)
        original_start(thread)
        raise startup_interrupt

    monkeypatch.setattr(Connection, "_read", read)
    monkeypatch.setattr(threading.Thread, "start", start)
    try:
        failed = launch.start(launch.scripted_command()).join()
        stream, = streams
        assert isinstance(failed.error, sakshi_acp.AgentNotEnded)
        assert failed.error.__cause__ is startup_interrupt
        assert "stdout close interrupted" in str(failed.error)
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


@pytest.mark.parametrize("worker_name, entry", [("acp-writer", "_write"), ("acp-reader", "_read")])
@pytest.mark.parametrize("interrupted", [False, True])
def test_worker_start_failure_ends_owned_connection(launch, monkeypatch, worker_name, entry, interrupted):
    error = KeyboardInterrupt("worker startup interrupted") if interrupted else RuntimeError("worker startup failed")
    release = threading.Event()
    threads = []
    connections = []
    original_start = threading.Thread.start
    original_entry = getattr(Connection, entry)
    start_workers = Connection._start_workers

    def start(connection):
        connections.append(connection)
        start_workers(connection)

    def delayed_entry(connection):
        assert release.wait(WAIT)
        original_entry(connection)

    def start_thread(thread):
        if thread.name == worker_name:
            if interrupted:
                original_start(thread)
                threads.append(thread)
            raise error
        original_start(thread)
        if thread.name in ("acp-writer", "acp-reader"):
            threads.append(thread)

    monkeypatch.setattr(Connection, "_start_workers", start)
    monkeypatch.setattr(Connection, entry, delayed_entry)
    monkeypatch.setattr(threading.Thread, "start", start_thread)
    try:
        failed = launch.start(launch.scripted_command()).join()
        assert failed.error is error
        connection, = connections
        assert connection.closed
        assert launch.process.returncode is not None
        assert launch.process.stdin.closed and launch.process.stdout.closed
    finally:
        release.set()
        for thread in threads:
            thread.join(WAIT)
            assert not thread.is_alive()


@pytest.mark.parametrize("published", [False, True])
def test_interrupted_connection_handoff_cleans_up_before_workers_start(launch, monkeypatch, published):
    interrupt = KeyboardInterrupt("connection handoff interrupted")
    connections = []
    original = session.Agent.__setattr__

    def set_attribute(agent, name, value):
        if name != "connection":
            return original(agent, name, value)
        connections.append(value)
        if published:
            original(agent, name, value)
        raise interrupt

    monkeypatch.setattr(session.Agent, "__setattr__", set_attribute)
    failed = launch.start(launch.scripted_command()).join()
    assert failed.error is interrupt
    connection, = connections
    assert connection.closed == published
    assert connection._reader.ident is None and connection._writer.ident is None
    assert launch.process.returncode is not None
    assert launch.process.stdin.closed and launch.process.stdout.closed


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
