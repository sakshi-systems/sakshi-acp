"""Exercise dedicated-account authorization without executing the helper."""

import importlib
import os
import signal
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from sakshi_acp import RunAs, UserEndRefused, UserEndReport, UserEndUncertain, end_user
from sakshi_acp import platforms
from sakshi_acp.platforms import ProcessRecord
from sakshi_acp.platforms.linux import LinuxReader

operation = importlib.import_module("sakshi_acp.user_end")
UID = 1200
CALLER = (1000, 1001, 1002)
RUN_AS = RunAs(("/trusted-prefix", "--"), "agent-path", "agent-directory")
EARLIER = ProcessRecord(8, 1, UID, 99, "earlier")


@pytest.fixture(autouse=True)
def forbid_execution(monkeypatch):
    reached = []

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

    yield
    assert not reached


class Pipe:
    def __init__(self):
        self.closed = False
        self.failure = None

    def close(self):
        self.closed = True
        if self.failure:
            raise self.failure


class Exchange:
    def __init__(self, monkeypatch):
        self.stdin, self.stdout = Pipe(), Pipe()
        self.stdin.write = self.write
        self.status = 0
        self.wait_error = None
        self.stdout.readline = self.read_output
        self.output = [b"1200\n"]
        self.write_result = None
        self.launches = []
        self.writes = []
        self.events = []
        self.snapshot = []
        monkeypatch.setattr(platforms, "sys", SimpleNamespace(platform="linux"))
        monkeypatch.setattr(operation, "os", SimpleNamespace(getresuid=lambda: CALLER))
        monkeypatch.setattr(operation, "subprocess", SimpleNamespace(
            Popen=self.launch, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
        ))

    def launch(self, argv, **options):
        self.launches.append((argv, options))
        return self

    def read_output(self, limit):
        line = bytearray()
        while len(line) < limit:
            assert self.output, "readline is waiting for more data"
            chunk = self.output[0]
            if not chunk:
                break
            piece = chunk[:limit - len(line)]
            newline = piece.find(b"\n")
            if newline >= 0:
                piece = piece[:newline + 1]
            line.extend(piece)
            if len(piece) < len(chunk):
                self.output[0] = chunk[len(piece):]
            else:
                self.output.pop(0)
            if newline >= 0:
                break
        return bytes(line)

    def write(self, value):
        self.events.append("write")
        self.writes.append(value)
        if isinstance(self.write_result, BaseException):
            raise self.write_result
        return len(value) if self.write_result is None else self.write_result

    def wait(self):
        assert self.stdin.closed and self.stdout.closed
        self.events.append("wait")
        if self.wait_error:
            raise self.wait_error
        return self.status

    def now(self):
        self.events.append("now")
        return 100

    def of_user(self, uid):
        self.events.append(("list", uid))
        if isinstance(self.snapshot, BaseException):
            raise self.snapshot
        return self.snapshot

    def assert_refused(self, *, launched=True):
        assert not self.writes
        assert len(self.launches) == int(launched)
        assert self.events == (["wait"] if launched else [])


@pytest.fixture
def exchange(monkeypatch):
    return Exchange(monkeypatch)


@pytest.mark.parametrize("prefix", [None, (), ("", "--")])
def test_refuses_missing_executable(exchange, prefix):
    with pytest.raises(UserEndRefused):
        end_user(replace(RUN_AS, prefix=prefix), exchange)
    exchange.assert_refused(launched=False)


@pytest.mark.parametrize(("available", "unavailable"), [
    (None, {}), (None, {"now": None}), ("of_user", {}),
    ("now", {}), ("now", {"of_user": 42}),
])
def test_refuses_unavailable_reader(exchange, available, unavailable):
    reader = SimpleNamespace(**unavailable)
    if available is not None:
        setattr(reader, available, getattr(exchange, available))
    with pytest.raises(UserEndRefused):
        end_user(RUN_AS, reader)
    exchange.assert_refused(launched=False)


def test_refuses_unsupported_platform(exchange, monkeypatch):
    monkeypatch.setattr(platforms.sys, "platform", "win32")
    with pytest.raises(UserEndRefused, match="platform"):
        end_user(RUN_AS, exchange)
    exchange.assert_refused(launched=False)


def test_refuses_unreadable_caller_credentials(exchange, monkeypatch):
    def unreadable():
        raise OSError()

    monkeypatch.setattr(operation.os, "getresuid", unreadable)
    with pytest.raises(UserEndRefused):
        end_user(RUN_AS, exchange)
    exchange.assert_refused(launched=False)


def test_darwin_uses_real_and_effective_caller_uids(exchange, monkeypatch):
    if os.uname().sysname != "Darwin":
        pytest.skip("Darwin reader needs libproc")
    monkeypatch.setattr(platforms.sys, "platform", "darwin")
    monkeypatch.setattr(operation, "os", SimpleNamespace(
        getuid=lambda: CALLER[0], geteuid=lambda: CALLER[1],
    ))
    end_user(RUN_AS, exchange)
    argv, _ = exchange.launches[0]
    script = argv[len(RUN_AS.prefix) + 2]
    assert "/proc/self/status" not in script
    assert argv[-2:] == [str(uid) for uid in CALLER[:2]]


@pytest.mark.parametrize("output", [
    b"", b"1200", b"1200\r\n", b"1200 1200\n", b"\xff\n",
    b"+1200\n", b"-1\n", b"12345678901\n",
])
def test_refuses_malformed_report(exchange, output):
    exchange.output = [output] if output.endswith(b"\n") else [output, b""]
    with pytest.raises(UserEndRefused, match="invalid helper UID report"):
        end_user(RUN_AS, exchange)
    exchange.assert_refused()


@pytest.mark.parametrize("uid", [0, *CALLER, 4294967295])
def test_refuses_unsafe_uid_with_idle_output(exchange, uid):
    exchange.output = [f"{uid}\n".encode()]
    with pytest.raises(UserEndRefused, match="unsafe helper UID"):
        end_user(RUN_AS, exchange)
    exchange.assert_refused()


@pytest.mark.parametrize("status", [0, 137])
def test_authorizes_once_and_keeps_snapshot_in_reader_order(exchange, status):
    exchange.output = [b"1", b"20", b"0\nextra"]
    exchange.status = status
    later = ProcessRecord(9, 1, UID, 101, "later")
    equal = ProcessRecord(7, 1, UID, 100, "equal")
    exchange.snapshot = [later, EARLIER, equal]

    report = end_user(RUN_AS, exchange)

    assert report == UserEndReport(UID, 100, (later, EARLIER, equal))
    assert [record.command_name for record in report.processes] == ["later", "earlier", "equal"]
    assert report.survivors() == (EARLIER,)
    assert exchange.events == ["now", "write", "wait", ("list", UID)]
    assert exchange.writes == [b"go\n"]
    assert exchange.output == [b"extra"]
    assert len(exchange.launches) == 1
    argv, options = exchange.launches[0]
    assert argv[:4] == [*RUN_AS.prefix, "/bin/sh", "-c"]
    assert argv[6:] == [str(uid) for uid in CALLER]
    assert options == dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True)


def test_linux_helper_checks_credentials_and_ack_as_static_text(exchange, monkeypatch):
    def unexpected_constructor(*args, **kwargs):
        pytest.fail("guard selection constructed a host process reader")

    monkeypatch.setattr(LinuxReader, "__init__", unexpected_constructor)
    exchange.output = [b""]
    with pytest.raises(UserEndRefused):
        end_user(RUN_AS, exchange)
    script = exchange.launches[0][0][len(RUN_AS.prefix) + 2]
    checks = [
        'uid=$(/usr/bin/id -ru) || exit 1',
        'effective=$(/usr/bin/id -u) || exit 1',
        '[ "$uid" = "$effective" ] && [ "$uid" -gt 0 ] || exit 1',
        'for caller_uid; do\n    [ "$uid" -ne "$caller_uid" ] || exit 1\ndone',
        '[ "$key" = CapEff: ] && [ -z "$cap_eff_seen$extra" ]',
        '[ "$value" = 0000000000000000 ] || exit 1',
        'done < /proc/self/status || exit 1',
        '[ "$cap_eff_seen" = yes ] || exit 1',
        r"""printf '%s\n' "$uid" || exit 1""",
        'IFS= read -r ack && [ "$ack" = go ] || exit 1',
        'exec /bin/kill -KILL -1',
    ]
    positions = [script.index(check) for check in checks]
    assert positions == sorted(positions)
    exchange.assert_refused()


@pytest.mark.parametrize("result", [0, 2, BrokenPipeError()])
def test_failed_write_preserves_snapshot(exchange, result):
    exchange.write_result = result
    exchange.snapshot = [EARLIER]
    with pytest.raises(UserEndUncertain) as failure:
        end_user(RUN_AS, exchange)
    assert failure.value.report == UserEndReport(UID, 100, (EARLIER,))
    assert exchange.events == ["now", "write", "wait", ("list", UID)]
    assert exchange.writes == [b"go\n"]


def test_wait_failure_preserves_empty_snapshot(exchange):
    exchange.wait_error = OSError()
    with pytest.raises(UserEndUncertain, match="could not wait") as failure:
        end_user(RUN_AS, exchange)
    assert failure.value.report == UserEndReport(UID, 100, ())
    assert exchange.events == ["now", "write", "wait", ("list", UID)]


@pytest.mark.parametrize("authorize", [True, False])
def test_includes_cleanup_failure_and_closes_other_pipe(exchange, authorize):
    exchange.stdin.failure = OSError()
    if not authorize:
        exchange.output = [b""]
    with pytest.raises(UserEndUncertain if authorize else UserEndRefused, match="close helper input") as failure:
        end_user(RUN_AS, exchange)
    assert exchange.stdout.closed
    if authorize:
        assert failure.value.report == UserEndReport(UID, 100, ())
        assert exchange.events == ["now", "write", "wait", ("list", UID)]
    else:
        exchange.assert_refused()


def test_transport_and_listing_failures_are_both_reported(exchange):
    exchange.write_result = BrokenPipeError()
    exchange.snapshot = OSError()
    with pytest.raises(UserEndUncertain) as failure:
        end_user(RUN_AS, exchange)
    assert failure.value.report is None
    assert "authorization" in failure.value.diagnostic and "observe" in failure.value.diagnostic
    assert exchange.events == ["now", "write", "wait", ("list", UID)]


def test_mismatched_listing_uid_invalidates_entire_snapshot(exchange):
    exchange.snapshot = [EARLIER, replace(EARLIER, uid=0)]
    with pytest.raises(UserEndUncertain, match="different real UID") as failure:
        end_user(RUN_AS, exchange)
    assert failure.value.report is None
    assert exchange.events[-1] == ("list", UID)


def test_empty_listing_is_a_successful_observation(exchange):
    assert end_user(RUN_AS, exchange) == UserEndReport(UID, 100, ())
    assert exchange.events[-1] == ("list", UID)


@pytest.mark.parametrize("during_read", [True, False])
def test_interrupt_closes_pipes_without_waiting_or_observing(exchange, during_read):
    interrupt = KeyboardInterrupt()

    def interrupt_read(limit):
        raise interrupt

    if during_read:
        exchange.stdout.readline = interrupt_read
    else:
        exchange.write_result = interrupt
    with pytest.raises(KeyboardInterrupt) as failure:
        end_user(RUN_AS, exchange)
    assert failure.value is interrupt
    assert exchange.stdin.closed and exchange.stdout.closed
    assert exchange.writes == ([] if during_read else [b"go\n"])
    assert exchange.events == ([] if during_read else ["now", "write"])
