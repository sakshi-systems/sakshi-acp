"""Exercise dedicated-account authorization without executing the helper."""

import importlib
import linecache
import os
import re
import select
import signal
import subprocess
import sys
import threading
import traceback
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from sakshi_acp import RunAs, UserEndRefused, UserEndReport, UserEndUncertain, end_user
from sakshi_acp import processes
from sakshi_acp.platforms import ProcessRecord

operation = importlib.import_module("sakshi_acp.user_end")
UID = 1200
CALLER = (1000, 1001, 1002)
RUN_AS = RunAs(("/trusted-prefix", "--"), "agent-path", "agent-directory", UID)
HELPER = ProcessRecord(20, 10, UID, 20, "helper")
WRAPPER = ProcessRecord(10, 1, 0, 10, "wrapper")


@pytest.fixture(autouse=True)
def forbid_execution(monkeypatch):
    reached = []
    workers = []

    def forbidden(*args, **kwargs):
        reached.append(True)
        raise AssertionError("a real execution or signal path was reached")

    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, forbidden)
    for name in dir(os):
        if name.startswith(("exec", "spawn", "posix_spawn")) or name in (
            "system", "popen", "fork", "forkpty", "kill", "killpg", "pidfd_send_signal",
        ):
            monkeypatch.setattr(os, name, forbidden)
    monkeypatch.setattr(signal, "raise_signal", forbidden)
    if hasattr(signal, "pidfd_send_signal"):
        monkeypatch.setattr(signal, "pidfd_send_signal", forbidden)

    def worker_thread(*args, **kwargs):
        worker = threading.Thread(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(processes, "threading", SimpleNamespace(Thread=worker_thread))
    yield
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive()
    assert not reached


class Pipe:
    def __init__(self, fd):
        self.fd = fd
        self.closed = False
        self.failure = None

    def fileno(self):
        return self.fd

    def close(self):
        self.closed = True
        if self.failure:
            raise self.failure


class Process:
    def __init__(self, wrapped=False):
        self.pid = WRAPPER.pid if wrapped else HELPER.pid
        self.stdin, self.stdout = Pipe(3), Pipe(4)
        self.status = None
        self.completed_status = 0
        self.wait_failures = deque()
        self.waits = []
        self.stops = []

    def poll(self):
        return self.status

    def wait(self, *, timeout):
        assert self.stdin.closed, "the helper waits for EOF to confirm the frame boundary"
        self.waits.append(timeout)
        if self.wait_failures:
            raise self.wait_failures.popleft()
        self.status = self.completed_status
        return self.status

    def terminate(self):
        self.stops.append("terminate")

    def kill(self):
        self.stops.append("kill")


class Exchange:
    def __init__(self, *, wrapped=False):
        self.wrapped = wrapped
        self.process = Process(wrapped)
        self.clock = 20.0
        self.clock_error = None
        self.caller = CALLER
        self.output = deque([b"20 1200\n"])
        self.output_events = 0
        self.input_events = select.POLLOUT
        self.writes = []
        self.write_result = None
        self.launches = []
        self.lookups = deque()
        self.child_lists = deque()
        self.listings = []
        self.snapshot = []
        self.now_action = lambda: None
        self.blocking = {}

    def configure(self, monkeypatch, *, platform="linux"):
        monkeypatch.setattr(operation, "sys", SimpleNamespace(platform=platform))
        monkeypatch.setattr(operation, "time", SimpleNamespace(monotonic=self.monotonic))
        monkeypatch.setattr(operation, "os", SimpleNamespace(
            getresuid=lambda: self.caller, read=self.read_pipe, write=self.write_pipe,
            set_blocking=self.set_blocking,
        ))
        monkeypatch.setattr(operation, "_poll_for", self.poll_for)
        monkeypatch.setattr(processes, "subprocess", SimpleNamespace(
            Popen=self.launch, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
        ))

    def launch(self, argv, **options):
        self.launches.append((argv, options))
        return self.process

    def monotonic(self):
        if self.clock_error:
            raise self.clock_error
        return self.clock

    def set_blocking(self, fd, value):
        self.blocking[fd] = value

    def poll_for(self, fd, event):
        def poll(timeout):
            assert 0 <= timeout <= 5000
            if event == select.POLLIN:
                events = self.output_events or (select.POLLIN if self.output else 0)
            else:
                events = self.input_events
            return [(fd, events)] if events else []

        return SimpleNamespace(poll=poll)

    def read_pipe(self, fd, size):
        assert fd == self.process.stdout.fd and not self.blocking[fd]
        chunk = self.output.popleft()
        if len(chunk) > size:
            self.output.appendleft(chunk[size:])
        return chunk[:size]

    def write_pipe(self, fd, value):
        assert fd == self.process.stdin.fd and not self.blocking[fd]
        self.writes.append(value)
        if isinstance(self.write_result, BaseException):
            raise self.write_result
        return len(value) if self.write_result is None else self.write_result

    def read(self, pid):
        if self.lookups:
            action = self.lookups.popleft()
            return action() if callable(action) else action
        return (WRAPPER if self.wrapped else HELPER) if pid == self.process.pid else HELPER

    def children(self, pid):
        assert pid == WRAPPER.pid
        if self.child_lists:
            action = self.child_lists.popleft()
            return action() if callable(action) else action
        return [HELPER]

    def now(self):
        self.now_action()
        return 100

    def of_user(self, uid):
        self.listings.append(uid)
        if isinstance(self.snapshot, BaseException):
            raise self.snapshot
        return self.snapshot

    def assert_clean(self):
        assert self.process.stdin.closed and self.process.stdout.closed
        assert self.process.waits and self.process.status is not None

    def assert_refused(self, *, launched=True):
        assert not self.writes and not self.listings
        assert len(self.launches) == int(launched)
        if launched:
            self.assert_clean()


@pytest.fixture
def exchange(monkeypatch, forbid_execution):
    machine = Exchange()
    machine.configure(monkeypatch)
    return machine


@pytest.mark.parametrize("uid", [None, False, True, 0, -1, "1200", 1200.0, 4294967295, *CALLER])
def test_refuses_invalid_or_caller_uid(exchange, uid):
    with pytest.raises(UserEndRefused):
        end_user(replace(RUN_AS, expected_uid=uid), exchange)
    exchange.assert_refused(launched=False)


@pytest.mark.parametrize("prefix", [None, (), ("", "--")])
def test_refuses_missing_executable(exchange, prefix):
    with pytest.raises(UserEndRefused):
        end_user(replace(RUN_AS, prefix=prefix), exchange)
    exchange.assert_refused(launched=False)


@pytest.mark.parametrize("reader", [None, object(), SimpleNamespace(now=None)])
def test_refuses_unavailable_reader(exchange, reader):
    with pytest.raises(UserEndRefused):
        end_user(RUN_AS, reader)
    exchange.assert_refused(launched=False)


def test_refuses_unsupported_platform(exchange, monkeypatch):
    monkeypatch.setattr(operation.sys, "platform", "win32")
    with pytest.raises(UserEndRefused, match="platform"):
        end_user(RUN_AS, exchange)
    exchange.assert_refused(launched=False)


def test_refuses_unreadable_caller_credentials(exchange, monkeypatch):
    def unreadable():
        raise OSError("private details")

    monkeypatch.setattr(operation.os, "getresuid", unreadable)
    with pytest.raises(UserEndRefused) as failure:
        end_user(RUN_AS, exchange)
    assert "private details" not in failure.value.diagnostic
    exchange.assert_refused(launched=False)


def test_darwin_uses_real_and_effective_caller_uids(exchange, monkeypatch):
    exchange.configure(monkeypatch, platform="darwin")
    monkeypatch.delattr(operation.os, "getresuid")
    monkeypatch.setattr(operation.os, "getuid", lambda: CALLER[0], raising=False)
    monkeypatch.setattr(operation.os, "geteuid", lambda: CALLER[1], raising=False)
    with pytest.raises(UserEndRefused):
        end_user(replace(RUN_AS, expected_uid=CALLER[1]), exchange)
    exchange.assert_refused(launched=False)
    end_user(RUN_AS, exchange)
    assert "/proc/self/status" not in exchange.launches[0][0][-1]


@pytest.mark.parametrize("output", [
    [b""], [b"20 ", b""], [b"\xff 1200\n"], [b"20\t1200\n"], [b"banner\n", b"20 1200\n"],
    [b"20 1200\r\n"], [b"20  1200\n"], [b"20 1200\nextra"], [b"20 1200\n", b"x"],
    [b"20 0\n"], [b"20 1201\n"], [b"0 1200\n"], [b"2147483648 1200\n"],
    [b"00000000020 1200\n"], [b"20 00000001200\n"], [b"+20 1200\n"],
])
def test_refuses_malformed_report(exchange, output):
    exchange.output = deque(output)
    with pytest.raises(UserEndRefused):
        end_user(RUN_AS, exchange)
    exchange.assert_refused()


@pytest.mark.parametrize("record", [
    None, replace(HELPER, started=21), replace(HELPER, uid=0), replace(HELPER, parent=11),
])
def test_refuses_changed_helper_identity(exchange, record):
    exchange.lookups = deque([HELPER, record])
    with pytest.raises(UserEndRefused, match="helper identity"):
        end_user(RUN_AS, exchange)
    exchange.assert_refused()


@pytest.mark.parametrize("uid", [0, UID + 1])
def test_refuses_initial_helper_uid_mismatch(exchange, uid):
    exchange.lookups.append(replace(HELPER, uid=uid))
    with pytest.raises(UserEndRefused, match="helper process UID"):
        end_user(RUN_AS, exchange)
    exchange.assert_refused()


@pytest.mark.parametrize("second_child", [
    replace(HELPER, pid=21), replace(HELPER, uid=0), replace(HELPER, parent=11),
])
def test_rechecks_sole_child_and_full_identity(monkeypatch, second_child):
    machine = Exchange(wrapped=True)
    machine.configure(monkeypatch)
    second = [HELPER, second_child] if second_child.pid != HELPER.pid else [second_child]
    machine.child_lists = deque([[HELPER], second])
    with pytest.raises(UserEndRefused, match="topology"):
        end_user(RUN_AS, machine)
    machine.assert_refused()


@pytest.mark.parametrize("wrapper", [replace(WRAPPER, uid=1), replace(WRAPPER, parent=2)])
def test_refuses_changed_wrapper_identity(monkeypatch, wrapper):
    machine = Exchange(wrapped=True)
    machine.configure(monkeypatch)
    machine.lookups = deque([WRAPPER, HELPER, wrapper])
    with pytest.raises(UserEndRefused, match="launch identity"):
        end_user(RUN_AS, machine)
    machine.assert_refused()


def test_refuses_initial_ambiguity(monkeypatch):
    machine = Exchange(wrapped=True)
    machine.configure(monkeypatch)
    machine.child_lists = deque([[HELPER, replace(HELPER, pid=21)]])
    with pytest.raises(UserEndRefused, match="sole direct child"):
        end_user(RUN_AS, machine)
    machine.assert_refused()


@pytest.mark.parametrize(("attribute", "value"), [
    ("output", deque([b"late output"])),
    ("output_events", select.POLLHUP),
    ("output_events", select.POLLERR),
    ("caller", (1000, 1001, UID)),
    ("input_events", 0),
    ("input_events", select.POLLOUT | select.POLLERR),
])
def test_rechecks_exchange_after_cutoff(exchange, attribute, value):
    exchange.now_action = lambda: setattr(exchange, attribute, value)
    with pytest.raises(UserEndRefused):
        end_user(RUN_AS, exchange)
    exchange.assert_refused()


@pytest.mark.parametrize("before_cutoff", [True, False])
def test_refuses_early_exit(exchange, before_cutoff):
    if before_cutoff:
        exchange.process.status = 1
    else:
        exchange.now_action = lambda: setattr(exchange.process, "status", 1)
    with pytest.raises(UserEndRefused):
        end_user(RUN_AS, exchange)
    exchange.assert_refused()


@pytest.mark.parametrize("where", ["lookup", "cutoff", "topology"])
def test_slow_verification_uses_original_deadline(monkeypatch, where):
    machine = Exchange(wrapped=where == "topology")
    machine.configure(monkeypatch)

    def delay(result):
        machine.clock += 5.0
        return result

    if where == "lookup":
        machine.lookups.append(lambda: delay(HELPER))
    elif where == "topology":
        machine.child_lists.extend([[HELPER], lambda: delay([HELPER])])
    else:
        machine.now_action = lambda: delay(None)
    with pytest.raises(UserEndRefused, match="timed out"):
        end_user(RUN_AS, machine)
    machine.assert_refused()


def test_deadline_starts_before_caller_receives_handle(exchange, monkeypatch):
    class DelayedFuture(Future):
        def result(self, *args, **kwargs):
            result = super().result(*args, **kwargs)
            exchange.clock += 5
            return result

    monkeypatch.setattr(operation, "Future", DelayedFuture)
    with pytest.raises(UserEndRefused, match="timed out"):
        end_user(RUN_AS, exchange)
    exchange.assert_refused()


def test_failed_publication_clock_retains_handle(exchange):
    exchange.clock_error = OSError("private clock failure")
    with pytest.raises(UserEndRefused, match="timestamp") as failure:
        end_user(RUN_AS, exchange)
    assert isinstance(failure.value.__cause__, OSError)
    assert "private clock failure" not in "".join(traceback.format_exception(failure.value))
    exchange.assert_refused()


def test_interrupt_before_worker_claim_cancels_creation(exchange, monkeypatch):
    pending = []
    interrupt = KeyboardInterrupt()

    def start_worker(*, target, name):
        pending.append(target)
        raise interrupt

    monkeypatch.setattr(processes, "threading", SimpleNamespace(Thread=start_worker))
    with pytest.raises(KeyboardInterrupt) as failure:
        end_user(RUN_AS, exchange)
    assert failure.value is interrupt
    assert len(pending) == 1
    pending[0]()
    exchange.assert_refused(launched=False)


def test_interrupt_after_worker_claim_recovers_handle(exchange, monkeypatch):
    claimed, release = threading.Event(), threading.Event()
    interrupt = KeyboardInterrupt()
    inert_launch = exchange.launch
    workers = []

    def create(*args, **kwargs):
        claimed.set()
        assert release.wait(5)
        return inert_launch(*args, **kwargs)

    def thread(*args, **kwargs):
        worker = threading.Thread(*args, **kwargs)
        workers.append(worker)
        return worker

    class InterruptedFuture(Future):
        def result(self, *args, **kwargs):
            if not release.is_set():
                assert claimed.wait(5)
                raise interrupt
            return super().result(*args, **kwargs)

        def exception(self, *args, **kwargs):
            release.set()
            return super().exception(*args, **kwargs)

    monkeypatch.setattr(processes, "threading", SimpleNamespace(Thread=thread))
    monkeypatch.setattr(processes.subprocess, "Popen", create)
    monkeypatch.setattr(operation, "Future", InterruptedFuture)
    try:
        with pytest.raises(KeyboardInterrupt) as failure:
            end_user(RUN_AS, exchange)
        assert failure.value is interrupt
        exchange.assert_refused()
    finally:
        release.set()
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()


@pytest.mark.parametrize(("wrapped", "status"), [(False, 0), (True, 137)])
def test_authorizes_once_and_keeps_snapshot_in_reader_order(monkeypatch, wrapped, status):
    machine = Exchange(wrapped=wrapped)
    machine.configure(monkeypatch)
    machine.output = deque([b"2", b"0 12", b"00", b"\n"])
    machine.process.completed_status = status
    later = ProcessRecord(9, 1, UID, 101, "later")
    earlier = ProcessRecord(8, 1, UID, 99, "earlier")
    equal = ProcessRecord(7, 1, UID, 100, "equal")
    machine.snapshot = [later, earlier, equal]
    report = end_user(RUN_AS, machine)
    assert isinstance(report, UserEndReport)
    assert (report.uid, report.began) == (UID, 100)
    assert report.processes == (later, earlier, equal)
    assert [record.command_name for record in report.processes] == ["later", "earlier", "equal"]
    assert report.survivors() == (earlier,)
    machine.snapshot.clear()
    assert len(report.processes) == 3
    assert machine.listings == [UID]
    assert machine.writes == [b"end-user\n"]
    assert len(machine.launches) == 1
    argv, options = machine.launches[0]
    assert argv[:-1] == [*RUN_AS.prefix, "/bin/sh", "-c"]
    assert options == dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           text=False, bufsize=0, start_new_session=True, env=None)
    script = argv[-1]
    assert RUN_AS.path not in script and RUN_AS.start_dir not in script
    assert script.rstrip().endswith("exec /bin/kill -KILL -1")
    machine.assert_clean()


def test_linux_helper_checks_credentials_and_ack_as_static_text(exchange):
    exchange.output = deque([b""])
    with pytest.raises(UserEndRefused):
        end_user(RUN_AS, exchange)
    script = exchange.launches[0][0][-1]
    assert "[ ! -t 0 ] && [ ! -t 1 ] && [ -p /dev/fd/0 ] && [ -p /dev/fd/1 ]" in script
    assert "/usr/bin/id -ru" in script and "/usr/bin/id -u" in script
    assert '[ "$uid" = "$effective" ] && [ "$uid" -gt 0 ]' in script
    assert "done < /proc/self/status || exit 1" in script
    assert all(f'[ "${field}" = "$uid" ]' in script for field in "abcd")
    assert "CapInh:|CapPrm:|CapEff:|CapAmb:" in script
    assert "*[!0]*" in script and '[ "$rows" -eq 5 ]' in script
    assert '*" $key "*) exit 1' in script
    assert script.index("65 6e 64 2d 75 73 65 72 0a") < script.index("exec /bin/kill -KILL -1")
    exchange.assert_refused()


@pytest.mark.parametrize(("payload", "accepted"), [
    (b"end-user\n", True),
    (b"end-user\nX", False),
    (b"end-user\n\x00", False),
    (b"end-user\n\n", False),
    (b"end-user\ntrailing bytes", False),
    (b"", False),
    (b"end-user", False),
    (b"end-user\x00", False),
])
def test_helper_acknowledgment_frame_as_data(exchange, payload, accepted):
    end_user(RUN_AS, exchange)
    script = exchange.launches[0][0][-1]
    read = re.search(r"ack=\$\(/usr/bin/od -An -v -N (\d+) -tx1\) \|\| exit 1", script)
    compare = re.search(r"""set -- \$ack\n\[ "\$\*" = '([0-9a-f ]+)' \] \|\| exit 1""", script)
    assert read is not None and compare is not None
    # Model the configured byte limit at EOF and the comparison of od's hex words.
    encoded = payload[:int(read[1])].hex(" ")
    assert (encoded == compare[1]) is accepted


def test_interrupt_entering_cleanup_keeps_snapshot(exchange, monkeypatch):
    original_cleanup = operation._cleanup
    interrupt = KeyboardInterrupt()
    cleanup_calls = []
    exchange.snapshot = [HELPER]

    def interrupted_cleanup(process, reaped, failures):
        cleanup_calls.append(process)
        if len(cleanup_calls) == 1:
            assert exchange.writes == [b"end-user\n"]
            assert not process.stdout.closed and not exchange.listings
            raise interrupt
        return original_cleanup(process, reaped, failures)

    monkeypatch.setattr(operation, "_cleanup", interrupted_cleanup)
    with pytest.raises(UserEndUncertain, match="interrupted during helper cleanup") as failure:
        end_user(RUN_AS, exchange)
    assert isinstance(failure.value.__cause__, InterruptedError)
    assert failure.value.report.processes == (HELPER,)
    assert cleanup_calls == [exchange.process, exchange.process]
    assert exchange.listings == [UID] and exchange.writes == [b"end-user\n"]
    exchange.assert_clean()


@pytest.mark.parametrize("result", [0, 4, KeyboardInterrupt(), BrokenPipeError("private transport details")])
def test_failed_write_preserves_snapshot(exchange, result):
    exchange.write_result = result
    exchange.snapshot = [HELPER]
    with pytest.raises(UserEndUncertain) as failure:
        end_user(RUN_AS, exchange)
    assert failure.value.report.processes == (HELPER,)
    if isinstance(result, BaseException):
        assert failure.value.__cause__ is not result
        assert "private transport details" not in "".join(traceback.format_exception(failure.value))
    assert "private transport details" not in failure.value.diagnostic
    assert exchange.listings == [UID] and exchange.writes == [b"end-user\n"]
    exchange.assert_clean()


def test_wait_has_independent_five_second_limit(exchange):
    exchange.now_action = lambda: setattr(exchange, "clock", 24.9)
    sentinel = "private-prefix-argument"
    run_as = replace(RUN_AS, prefix=(*RUN_AS.prefix, sentinel))
    timeout = subprocess.TimeoutExpired(run_as.prefix, 5)
    exchange.process.wait_failures.extend([timeout, timeout, timeout])
    with pytest.raises(UserEndUncertain, match="wait") as failure:
        end_user(run_as, exchange)
    assert isinstance(failure.value.__cause__, TimeoutError)
    rendered = "".join(traceback.format_exception(failure.value))
    assert "wait for the authorized helper after 5 seconds" in rendered
    assert sentinel not in rendered
    assert failure.value.report.processes == ()
    assert exchange.process.waits == [5, 5, 5, 5]
    assert exchange.process.stops == ["terminate", "kill"]
    assert exchange.writes == [b"end-user\n"] and exchange.listings == [UID]
    exchange.assert_clean()


def test_reap_timeout_still_observes_the_account(exchange):
    timeout = subprocess.TimeoutExpired("private argv", 5)
    exchange.process.wait_failures.extend([timeout] * 4)
    with pytest.raises(UserEndUncertain, match="timed out reaping") as failure:
        end_user(RUN_AS, exchange)
    assert isinstance(failure.value.__cause__, TimeoutError)
    assert failure.value.report == UserEndReport(UID, 100, ())
    assert exchange.process.stdin.closed and exchange.process.stdout.closed
    assert exchange.listings == [UID]


@pytest.mark.parametrize("authorize", [True, False])
def test_includes_cleanup_failure_and_closes_other_pipe(exchange, authorize):
    exchange.process.stdin.failure = OSError("private cleanup details")
    if not authorize:
        exchange.output = deque([b""])
    with pytest.raises(UserEndUncertain if authorize else UserEndRefused, match="close helper input") as failure:
        end_user(RUN_AS, exchange)
    assert "private cleanup details" not in failure.value.diagnostic
    if authorize:
        assert failure.value.report.processes == ()
        assert exchange.listings == [UID]
    else:
        exchange.assert_refused()
    exchange.assert_clean()


def test_transport_and_listing_failures_are_both_reported(exchange):
    exchange.write_result = BrokenPipeError()
    exchange.snapshot = OSError("private reader details")
    with pytest.raises(UserEndUncertain) as failure:
        end_user(RUN_AS, exchange)
    assert isinstance(failure.value.__cause__, OSError)
    assert "private reader details" not in "".join(traceback.format_exception(failure.value))
    assert failure.value.report is None
    assert "authorization" in failure.value.diagnostic and "observe" in failure.value.diagnostic
    assert "private reader details" not in failure.value.diagnostic
    assert exchange.writes == [b"end-user\n"] and exchange.listings == [UID]
    exchange.assert_clean()


def test_mismatched_listing_uid_invalidates_entire_snapshot(exchange):
    exchange.snapshot = [HELPER, replace(HELPER, uid=0)]
    with pytest.raises(UserEndUncertain, match="different real UID") as failure:
        end_user(RUN_AS, exchange)
    assert failure.value.report is None and exchange.listings == [UID]
    exchange.assert_clean()


def test_empty_listing_is_a_successful_observation(exchange):
    assert end_user(RUN_AS, exchange) == UserEndReport(UID, 100, ())
    assert exchange.listings == [UID]


def test_concurrent_requests_each_own_their_launch_and_write(monkeypatch):
    machines = {uid: Exchange() for uid in (UID, UID + 1)}
    by_fd = {}
    for uid, machine in machines.items():
        machine.process.pid = uid
        machine.process.stdin.fd, machine.process.stdout.fd = uid * 2, uid * 2 + 1
        machine.output = deque([f"{uid} {uid}\n".encode()])
        record = replace(HELPER, pid=uid, uid=uid)
        machine.lookups = deque([record] * 3)
        machine.snapshot = [record]
        for pipe in (machine.process.stdin, machine.process.stdout):
            by_fd[pipe.fd] = machine

    machines[UID].configure(monkeypatch)
    monkeypatch.setattr(processes.subprocess, "Popen", lambda argv, **kw: machines[int(argv[0])].launch(argv, **kw))
    monkeypatch.setattr(operation, "_poll_for", lambda fd, event: by_fd[fd].poll_for(fd, event))
    for name in ("read", "write", "set_blocking"):
        method = {"read": "read_pipe", "write": "write_pipe", "set_blocking": "set_blocking"}[name]
        monkeypatch.setattr(operation.os, name, lambda fd, *args, method=method: getattr(by_fd[fd], method)(fd, *args))

    barrier = threading.Barrier(len(machines))
    for machine in machines.values():
        machine.now_action = lambda: barrier.wait(timeout=5)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {
            uid: pool.submit(end_user, replace(RUN_AS, prefix=(str(uid),), expected_uid=uid), machine)
            for uid, machine in machines.items()
        }
        for uid, future in futures.items():
            assert future.result(timeout=5).uid == uid

    for uid, machine in machines.items():
        assert machine.writes == [b"end-user\n"] and machine.listings == [uid]
        assert len(machine.launches) == 1
        machine.assert_clean()


@pytest.mark.parametrize("boundary", ["cleanup", "records", "snapshot", "report"])
def test_interrupt_at_finish_boundaries_keeps_evidence(exchange, boundary):
    exchange.snapshot = [HELPER]
    previous = sys.gettrace()

    def interrupt(frame, event, arg):
        if event == "line" and frame.f_code is operation._Attempt.finish.__code__:
            attempt = frame.f_locals["self"]
            if ((boundary == "cleanup" and not attempt.cleaned)
                    or (boundary == "records" and attempt.listing_result and attempt.snapshot is None)
                    or (boundary == "snapshot" and attempt.snapshot is not None and attempt.report is None)
                    or (boundary == "report" and attempt.report is not None)):
                raise KeyboardInterrupt("private interrupt")
        return interrupt

    try:
        sys.settrace(interrupt)
        with pytest.raises(UserEndUncertain) as failure:
            end_user(RUN_AS, exchange)
    finally:
        sys.settrace(previous)
    assert isinstance(failure.value.__cause__, InterruptedError)
    assert "private interrupt" not in "".join(traceback.format_exception(failure.value))
    assert failure.value.report.processes == (HELPER,)
    assert exchange.writes == [b"end-user\n"] and exchange.listings == [UID]
    assert exchange.process.waits == [5]
    exchange.assert_clean()


@pytest.mark.parametrize("error, number", [(FileNotFoundError, 2), (PermissionError, 13)])
def test_launch_failure_sanitizes_the_public_chain(exchange, monkeypatch, error, number):
    def fail(*args, **kwargs):
        exc = error(number, "private-message", "/private-executable")
        exc.add_note("private-note")
        raise exc from RuntimeError("private-cause")

    monkeypatch.setattr(processes.subprocess, "Popen", fail)
    with pytest.raises(UserEndRefused, match="launch") as failure:
        end_user(RUN_AS, exchange)
    cause = failure.value.__cause__
    assert cause.errno == number and cause.filename is None
    assert cause.__cause__ is cause.__context__ is cause.__traceback__ is None
    rendered = "".join(traceback.format_exception(failure.value))
    assert "private-" not in rendered
    assert f"Errno {number}" in rendered and "launch" in rendered
    exchange.assert_refused(launched=False)


@pytest.mark.parametrize("stage", ["transport", "cleanup", "listing"])
def test_uncertain_cause_omits_backend_details(exchange, stage):
    exc = RuntimeError("private-message")
    exc.__cause__ = ValueError("private-nested")
    exc.add_note("private-note")
    if stage == "transport":
        exchange.write_result = exc
    elif stage == "cleanup":
        exchange.process.stdout.failure = exc
    else:
        exchange.snapshot = exc
    with pytest.raises(UserEndUncertain) as failure:
        end_user(RUN_AS, exchange)
    assert "private-" not in "".join(traceback.format_exception(failure.value))
    assert failure.value.__cause__ is not exc
    assert (failure.value.report is None) == (stage == "listing")
    assert exchange.writes == [b"end-user\n"] and exchange.listings == [UID]
    exchange.assert_clean()


def test_interrupt_in_listing_does_not_repeat_it(exchange):
    exchange.snapshot = KeyboardInterrupt("private-listing")
    with pytest.raises(UserEndUncertain, match="observing") as failure:
        end_user(RUN_AS, exchange)
    assert failure.value.report is None
    assert "private-listing" not in "".join(traceback.format_exception(failure.value))
    assert exchange.writes == [b"end-user\n"] and exchange.listings == [UID]
    exchange.assert_clean()


def test_interrupt_before_listing_still_observes_once(exchange):
    exchange.snapshot = [HELPER]
    previous = sys.gettrace()
    interruptions = []

    def interrupt(frame, event, arg):
        if event == "line" and frame.f_code is operation._Attempt.finish.__code__:
            line = linecache.getline(frame.f_code.co_filename, frame.f_lineno).strip()
            if not interruptions and line == "self.listing_result.extend(self.listing)":
                assert exchange.listings == []
                interruptions.append(True)
                raise KeyboardInterrupt("private interrupt before listing")
        return interrupt

    try:
        sys.settrace(interrupt)
        with pytest.raises(UserEndUncertain, match="observing") as failure:
            end_user(RUN_AS, exchange)
    finally:
        sys.settrace(previous)
    assert interruptions == [True]
    assert failure.value.report.processes == (HELPER,)
    assert exchange.writes == [b"end-user\n"] and exchange.listings == [UID]
    exchange.assert_clean()


def test_cleanup_failure_survives_later_interrupt(exchange):
    exchange.write_result = BrokenPipeError()
    exchange.process.stdin.failure = OSError("private input close error")
    exchange.process.stdout.failure = KeyboardInterrupt("private output close interrupt")
    exchange.snapshot = [HELPER]

    with pytest.raises(UserEndUncertain) as failure:
        end_user(RUN_AS, exchange)

    assert "could not close helper input" in failure.value.diagnostic
    assert "interrupted during helper cleanup" in failure.value.diagnostic
    assert "private " not in "".join(traceback.format_exception(failure.value))
    assert failure.value.report.processes == (HELPER,)
    assert exchange.writes == [b"end-user\n"] and exchange.listings == [UID]
    exchange.assert_clean()


@pytest.mark.parametrize("rows", [[], [HELPER]])
def test_interrupt_at_first_instruction_after_listing_return(exchange, rows):
    exchange.snapshot = rows
    returned = False
    interrupted = False
    previous = sys.gettrace()

    def interrupt(frame, event, arg):
        nonlocal returned, interrupted
        if frame.f_code is Exchange.of_user.__code__ and event == "return" and arg is rows:
            returned = True
        if frame.f_code is operation._Attempt.finish.__code__:
            frame.f_trace_opcodes = True
            if returned and event == "opcode":
                interrupted = True
                raise KeyboardInterrupt("private interrupt after listing")
        return interrupt

    # Python 3.12 checks for opcode tracing on existing frames at installation.
    caller = sys._getframe()
    old_opcodes = caller.f_trace_opcodes
    try:
        caller.f_trace_opcodes = True
        sys.settrace(interrupt)
        with pytest.raises(UserEndUncertain, match="observing") as failure:
            end_user(RUN_AS, exchange)
    finally:
        sys.settrace(previous)
        caller.f_trace_opcodes = old_opcodes
    assert interrupted
    assert failure.value.report == UserEndReport(UID, 100, tuple(rows))
    assert exchange.writes == [b"end-user\n"] and exchange.listings == [UID]
    exchange.assert_clean()
