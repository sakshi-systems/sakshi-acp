"""Authorize one verified helper for a dedicated account and observe its processes."""

from __future__ import annotations

import math
import os
import re
import select
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import Future
from dataclasses import dataclass, field

from .platforms import ProcessReaderProtocol, ProcessRecord
from .processes import CLEANUP_TIMEOUT, LAUNCH_TIMEOUT, RunAs, _poll_for, _recover_launch, _spawn_argv
from .types import SakshiAcpError

_ACK = b"end-user\n"
_HELPER_WAIT = 5.0
_MAX_UID = 4294967294
_HELPER_IDENTIFY = r"""
[ ! -t 0 ] && [ ! -t 1 ] && [ -p /dev/fd/0 ] && [ -p /dev/fd/1 ] || exit 1
LC_ALL=C
export LC_ALL
unset IFS
set -f
uid=$(/usr/bin/id -ru) || exit 1
effective=$(/usr/bin/id -u) || exit 1
case "$uid" in ''|*[!0-9]*) exit 1 ;; esac
[ "$uid" = "$effective" ] && [ "$uid" -gt 0 ] || exit 1
"""
_HELPER_LINUX = r"""
# Redirection keeps /proc/self bound to this shell.
seen=' '
rows=0
while :; do
    if ! read -r key a b c d extra; then
        [ -z "$key$a$b$c$d$extra" ] || exit 1
        break
    fi
    case "$key" in
        Uid:)
            [ "$a" = "$uid" ] && [ "$b" = "$uid" ] &&
                [ "$c" = "$uid" ] && [ "$d" = "$uid" ] && [ -z "$extra" ] || exit 1
            ;;
        CapInh:|CapPrm:|CapEff:|CapAmb:)
            [ -z "$b$c$d$extra" ] || exit 1
            case "$a" in ''|*[!0]*) exit 1 ;; esac
            ;;
        *) continue ;;
    esac
    case "$seen" in *" $key "*) exit 1 ;; esac
    seen="$seen$key "
    rows=$((rows + 1))
done < /proc/self/status || exit 1
[ "$rows" -eq 5 ] || exit 1
"""
_HELPER_AUTHORIZE = rf"""
printf '%s %s\n' "$$" "$uid" || exit 1
# Read one byte beyond the token so only EOF at its boundary confirms it.
# Compare hex so shell NUL handling cannot change the token.
ack=$(/usr/bin/od -An -v -N {len(_ACK) + 1} -tx1) || exit 1
set -- $ack
[ "$*" = '{_ACK.hex(" ")}' ] || exit 1
exec /bin/kill -KILL -1
"""


@dataclass(frozen=True)
class UserEndReport:
    """The visible real-UID snapshot following an authorized request."""

    uid: int
    began: int
    processes: tuple[ProcessRecord, ...]

    def survivors(self) -> tuple[ProcessRecord, ...]:
        return tuple(record for record in self.processes if record.started < self.began)


class UserEndRefused(SakshiAcpError):
    """The helper did not receive authorization."""

    def __init__(self, diagnostic: str):
        super().__init__(diagnostic)
        self.diagnostic = diagnostic


class UserEndUncertain(SakshiAcpError):
    """Authorization may have reached the helper."""

    def __init__(self, diagnostic: str, report: UserEndReport | None):
        super().__init__(diagnostic)
        self.diagnostic = diagnostic
        self.report = report


class _VerificationError(Exception):
    pass


@dataclass
class _PublishedHelper:
    process: subprocess.Popen
    published_at: float = 0.0
    clock_error: BaseException | None = None

    @classmethod
    def capture(cls, process: subprocess.Popen) -> _PublishedHelper:
        published = cls(process)
        try:
            published.published_at = time.monotonic()
        except BaseException as exc:
            published.clock_error = exc
        return published


def _caller_uids() -> tuple[int, ...]:
    getresuid = getattr(os, "getresuid", None)
    uids = getresuid() if getresuid is not None else (os.getuid(), os.geteuid())
    if len(uids) != (3 if getresuid is not None else 2) or any(
        type(uid) is not int or not 0 <= uid <= _MAX_UID for uid in uids
    ):
        raise _VerificationError("caller credentials are unavailable")
    return tuple(uids)


def _request(run_as: RunAs, reader: ProcessReaderProtocol) -> tuple[list[str], int, tuple[int, ...]]:
    linux = sys.platform.startswith("linux")
    if not (linux or sys.platform == "darwin"):
        raise _VerificationError("dedicated-account ending is unavailable on this platform")
    prefix = tuple(run_as.prefix or ())
    uid = run_as.expected_uid
    if not prefix or not prefix[0]:
        raise _VerificationError("a run-as executable is required")
    if type(uid) is not int or not 1 <= uid <= _MAX_UID:
        raise _VerificationError("a valid independently configured account UID is required")
    if not all(callable(getattr(reader, method, None)) for method in ("read", "children", "now", "of_user")):
        raise _VerificationError("a process reader with all required operations is required")
    caller = _caller_uids()
    if uid in caller:
        raise _VerificationError("the requested account matches a caller identity")
    helper = _HELPER_IDENTIFY + (_HELPER_LINUX if linux else "") + _HELPER_AUTHORIZE
    return [*prefix, "/bin/sh", "-c", helper], uid, caller


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if not math.isfinite(remaining) or remaining <= 0:
        raise _VerificationError("timed out confirming the waiting helper")
    return remaining


def _read_report(fd: int, output: select.poll, deadline: float, uid: int) -> int:
    report = bytearray()
    while b"\n" not in report and len(report) < 22:
        if not output.poll(math.ceil(_remaining(deadline) * 1000)):
            raise _VerificationError("timed out reading the waiting helper report")
        _remaining(deadline)
        chunk = os.read(fd, 22 - len(report))
        _remaining(deadline)
        if not chunk:
            raise _VerificationError("helper output closed before a complete report")
        report.extend(chunk)

    match = re.fullmatch(rb"([0-9]{1,10}) ([0-9]{1,10})\n", report)
    if match is None:
        raise _VerificationError("invalid waiting helper report")
    pid, reported_uid = (int(field) for field in match.groups())
    if not 1 <= pid <= 2147483647 or reported_uid != uid:
        raise _VerificationError("helper report does not match the requested account or PID range")
    return pid


def _identity(record: ProcessRecord) -> tuple[int, int, int, int]:
    return record.pid, record.started, record.parent, record.uid


def _verify_topology(process: subprocess.Popen, reader: ProcessReaderProtocol,
                     pid: int, uid: int, deadline: float) -> None:
    started = reader.read(process.pid)
    _remaining(deadline)
    if started is None or started.pid != process.pid or process.poll() is not None:
        raise _VerificationError("owned launch has no live process record")
    wrapped = pid != started.pid
    candidate = started
    if wrapped:
        children = reader.children(started.pid)
        _remaining(deadline)
        if len(children) != 1 or children[0].pid != pid or children[0].parent != started.pid:
            raise _VerificationError("helper is not the sole direct child of the owned launch")
        candidate = children[0]
    if candidate.uid != uid:
        raise _VerificationError("helper process UID does not match the requested account")

    verified = reader.read(pid)
    _remaining(deadline)
    if verified is None or _identity(verified) != _identity(candidate):
        raise _VerificationError("helper identity changed during verification")
    current = reader.read(started.pid)
    _remaining(deadline)
    if current is None or _identity(current) != _identity(started):
        raise _VerificationError("owned launch identity changed during verification")
    if wrapped:
        children = reader.children(started.pid)
        _remaining(deadline)
        if len(children) != 1 or _identity(children[0]) != _identity(verified):
            raise _VerificationError("helper topology changed during verification")


def _check_exchange(process: subprocess.Popen, caller: tuple[int, ...], output: select.poll,
                    input_ready: select.poll, deadline: float) -> None:
    if _caller_uids() != caller:
        raise _VerificationError("caller credentials changed during verification")
    if process.poll() is not None:
        raise _VerificationError("owned launch exited before authorization")
    events = input_ready.poll(0)
    if len(events) != 1 or events[0][1] != select.POLLOUT:
        raise _VerificationError("helper input is not writable")
    if output.poll(0):
        raise _VerificationError("unexpected output or closure before authorization")
    _remaining(deadline)


def _prepare_confirmation(process: subprocess.Popen, reader: ProcessReaderProtocol,
                          uid: int, caller: tuple[int, ...], deadline: float) -> tuple[int, int]:
    if process.stdin is None or process.stdout is None:
        raise _VerificationError("the helper requires input and output pipes")
    input_fd, output_fd = process.stdin.fileno(), process.stdout.fileno()
    os.set_blocking(output_fd, False)
    output = _poll_for(output_fd, select.POLLIN)
    pid = _read_report(output_fd, output, deadline, uid)
    if output.poll(0):
        raise _VerificationError("unexpected output or closure after the helper report")

    _verify_topology(process, reader, pid, uid, deadline)

    os.set_blocking(input_fd, False)
    input_ready = _poll_for(input_fd, select.POLLOUT)
    _check_exchange(process, caller, output, input_ready, deadline)
    began = reader.now()
    _remaining(deadline)
    _check_exchange(process, caller, output, input_ready, deadline)
    return input_fd, began


def _cleanup(process: subprocess.Popen, reaped: bool, failures: list[tuple[str, BaseException]]) -> None:
    for stream, diagnostic in ((process.stdin, "could not close helper input"),
                               (process.stdout, "could not close helper output")):
        try:
            if stream is not None and not stream.closed:
                stream.close()
        except KeyboardInterrupt:
            raise
        except BaseException as exc:
            failures.append((diagnostic, exc))
    if reaped:
        return

    # Give EOF a chance to stop the helper before acting on the owned handle.
    stops = (None, process.terminate, process.kill)
    for attempt, stop in enumerate(stops, start=1):
        if stop is not None:
            try:
                stop()
            except ProcessLookupError:
                pass
            except BaseException as exc:
                failures.append(("could not stop the owned launch during cleanup", exc))
        try:
            process.wait(timeout=CLEANUP_TIMEOUT)
            break
        except subprocess.TimeoutExpired as exc:
            if attempt == len(stops):
                failures.append(("timed out reaping the owned launch", exc))
        except BaseException as exc:
            failures.append(("could not reap the owned launch during cleanup", exc))


def _cause(stage: str, failure: BaseException) -> Exception:
    """Keep operational detail without retaining backend messages or exception chains."""
    if isinstance(failure, subprocess.TimeoutExpired):
        duration = failure.timeout
        if type(duration) in (int, float) and 0 <= duration <= 2**63 - 1:
            return TimeoutError(f"{stage} after {duration:g} seconds")
        return TimeoutError(stage)
    if isinstance(failure, OSError):
        number = failure.errno
        if type(number) is int and 0 < number <= 2147483647:
            return OSError(number, stage)
        return OSError(stage)
    if isinstance(failure, KeyboardInterrupt):
        return InterruptedError(stage)
    return RuntimeError(stage)


@dataclass
class _Attempt:
    launch: Future[_PublishedHelper] = field(default_factory=lambda: Future())
    published: _PublishedHelper | None = None
    uid: int = 0
    began: int = 0
    attempted: bool = False
    reaped: bool = False
    cleaned: bool = False
    listing: Iterator[list[ProcessRecord]] | None = None
    listing_result: list[list[ProcessRecord]] = field(default_factory=list)
    snapshot: tuple[ProcessRecord, ...] | None = None
    report: UserEndReport | None = None
    failures: list[tuple[str, BaseException]] = field(default_factory=list)

    def exchange(self, run_as: RunAs, reader: ProcessReaderProtocol) -> None:
        stage = "could not validate the dedicated-account request"
        try:
            argv, self.uid, caller = _request(run_as, reader)
            stage = "could not launch the waiting helper"
            self.published = _spawn_argv(argv, launch=self.launch, env=None, text=False, bufsize=0,
                                          capture=_PublishedHelper.capture)
            stage = "could not timestamp helper publication"
            if self.published.clock_error is not None:
                raise self.published.clock_error
            stage = "could not verify the waiting helper"
            deadline = self.published.published_at + LAUNCH_TIMEOUT
            _remaining(deadline)
            process = self.published.process
            fd, self.began = _prepare_confirmation(process, reader, self.uid, caller, deadline)
            stage = "could not send complete authorization"
            self.attempted = True
            if os.write(fd, _ACK) != len(_ACK):
                raise _VerificationError("short authorization write")
            stage = "could not close helper input to finish authorization"
            process.stdin.close()
            stage = "could not wait for the authorized helper"
            process.wait(timeout=_HELPER_WAIT)
            self.reaped = True
        except BaseException as exc:
            self.failures.append((str(exc) if type(exc) is _VerificationError else stage, exc))

    def interrupted(self, exc: KeyboardInterrupt) -> None:
        if not self.cleaned:
            stage = "interrupted during helper cleanup"
        elif self.report is None:
            stage = "interrupted observing the account processes"
        else:
            stage = "interrupted publishing account evidence"
        self.failures.append((stage, exc))

    def finish(self, reader: ProcessReaderProtocol) -> UserEndReport:
        if not self.cleaned:
            try:
                if self.published is None:
                    self.published = _recover_launch(self.launch)
                if self.published is not None:
                    _cleanup(self.published.process, self.reaped, self.failures)
            except Exception as exc:
                self.failures.append(("could not finish helper cleanup", exc))
            self.cleaned = True

        if self.attempted and self.report is None:
            try:
                if self.listing is None:
                    self.listing = map(reader.of_user, (self.uid,))
                if not self.listing_result:
                    # The map consumes the UID on entry. Built-in extend retains the
                    # returned list (even an empty one) before Python resumes here.
                    self.listing_result.extend(self.listing)
                if self.snapshot is None and self.listing_result:
                    self.snapshot = tuple(self.listing_result[0])
                if self.snapshot is not None:
                    if any(record.uid != self.uid for record in self.snapshot):
                        raise _VerificationError("process listing contains a different real UID")
                    self.report = UserEndReport(self.uid, self.began, self.snapshot)
            except KeyboardInterrupt:
                raise
            except BaseException as exc:
                stage = str(exc) if type(exc) is _VerificationError else "could not observe the account processes"
                self.failures.append((stage, exc))

        if self.failures:
            diagnostic = ", ".join(message for message, _ in self.failures)
            if self.attempted:
                raise UserEndUncertain(diagnostic, self.report) from _cause(*self.failures[0])
            for _, failure in self.failures:
                if not isinstance(failure, Exception):
                    raise failure
            raise UserEndRefused(diagnostic) from _cause(*self.failures[0])
        if self.report is None:
            raise UserEndUncertain("account observation unavailable", None)
        return self.report


def end_user(run_as: RunAs, reader: ProcessReaderProtocol) -> UserEndReport:
    """Authorize the waiting helper once and return the visible real-UID snapshot."""
    request = _Attempt()
    try:
        request.exchange(run_as, reader)
        return request.finish(reader)
    except KeyboardInterrupt as exc:
        if request.cleaned and not request.attempted:
            raise
        request.interrupted(exc)

    # Resume only unfinished cleanup and evidence work, never the exchange.
    while True:
        try:
            return request.finish(reader)
        except KeyboardInterrupt as exc:
            if not request.attempted and request.cleaned:
                raise
            request.interrupted(exc)
