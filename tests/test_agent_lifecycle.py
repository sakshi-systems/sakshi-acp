"""Lifecycle checks through start, close and ended, with independently owned fixtures."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

import pytest

import sakshi_acp
from sakshi_acp import processes, session
from sakshi_acp.platforms import process_reader
from sakshi_acp.rpc import Connection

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


def report_and_read(partial):
    pid = str(os.getpid()).encode("ascii")
    os.write(1, pid if partial else pid + b"\\n")
    received = bytearray()
    deadline = time.monotonic() + 10
    while not release.exists() and time.monotonic() < deadline:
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
    if not partial and received == b"go\\n":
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


if mode in ("report", "partial"):
    report_and_read(mode == "partial")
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
        if hasattr(processes, "kill_as"):
            real_kill_as = processes.kill_as

            def guarded_kill_as(run_as, pids, groups):
                if groups:
                    raise AssertionError(f"unexpected group targets: {groups}")
                if any(pid <= 1 or pid not in self.records or not self.alive(self.records[pid])
                       for pid in pids):
                    raise AssertionError(f"unverified kill targets: {pids}")
                real_kill_as(run_as, pids, groups)

            monkeypatch.setattr(processes, "kill_as", guarded_kill_as)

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
