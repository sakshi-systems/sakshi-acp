"""Authorize one helper for a dedicated account and observe its processes."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass

from .platforms import ProcessReaderProtocol, ProcessRecord, user_end_guard
from .processes import RunAs
from .types import SakshiAcpError, UnsupportedPlatform

_ACK = b"go\n"
_MAX_UID = 4294967294
_HELPER_IDENTIFY = r"""
[ ! -t 0 ] && [ ! -t 1 ] && [ -p /dev/fd/0 ] && [ -p /dev/fd/1 ] || exit 1
LC_ALL=C
export LC_ALL
unset IFS
uid=$(/usr/bin/id -ru) || exit 1
effective=$(/usr/bin/id -u) || exit 1
case "$uid" in ''|*[!0-9]*) exit 1 ;; esac
[ "$uid" = "$effective" ] && [ "$uid" -gt 0 ] || exit 1
for caller_uid; do
    [ "$uid" -ne "$caller_uid" ] || exit 1
done
"""
_HELPER_CONFIRM = r"""
printf '%s\n' "$uid" || exit 1
IFS= read -r ack && [ "$ack" = go ] || exit 1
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


def _caller_uids() -> tuple[int, ...]:
    getresuid = getattr(os, "getresuid", None)
    uids = getresuid() if getresuid is not None else (os.getuid(), os.geteuid())
    if len(uids) != (3 if getresuid is not None else 2) or any(
        type(uid) is not int or not 0 <= uid <= _MAX_UID for uid in uids
    ):
        raise UserEndRefused("caller credentials are unavailable")
    return tuple(uids)


def _request(run_as: RunAs, reader: ProcessReaderProtocol) -> tuple[list[str], tuple[int, ...]]:
    prefix = tuple(run_as.prefix or ())
    if not prefix or not prefix[0]:
        raise UserEndRefused("a run-as executable is required")
    if not all(callable(getattr(reader, method, None)) for method in ("now", "of_user")):
        raise UserEndRefused("a process reader with a clock and user listing is required")
    caller = _caller_uids()
    try:
        guard = user_end_guard()
    except UnsupportedPlatform:
        raise UserEndRefused("dedicated-account ending is unavailable on this platform") from None
    script = _HELPER_IDENTIFY + guard + _HELPER_CONFIRM
    return [*prefix, "/bin/sh", "-c", script, "user-end", *map(str, caller)], caller


def _reported_uid(report: bytes, caller: tuple[int, ...]) -> int:
    if re.fullmatch(rb"[0-9]{1,10}\n", report) is None:
        raise UserEndRefused("invalid helper UID report")
    uid = int(report)
    if not 1 <= uid <= _MAX_UID or uid in caller:
        raise UserEndRefused("unsafe helper UID")
    return uid


def _cleanup(process: subprocess.Popen, failures: list[str], *, interrupted: bool) -> None:
    for pipe, name in ((process.stdin, "input"), (process.stdout, "output")):
        try:
            if pipe is not None:
                pipe.close()
        except Exception:
            failures.append(f"could not close helper {name}")
    if interrupted:
        return
    try:
        process.wait()
    except Exception:
        failures.append("could not wait for the helper")


def end_user(run_as: RunAs, reader: ProcessReaderProtocol) -> UserEndReport:
    """Confirm the waiting helper once and return the visible real-UID snapshot."""
    process = None
    attempted = False
    interrupted = False
    failures: list[str] = []
    stage = "could not validate the dedicated-account request"
    try:
        argv, caller = _request(run_as, reader)
        stage = "could not launch the waiting helper"
        process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, start_new_session=True,
        )
        stage = "could not read the helper UID"
        if process.stdin is None or process.stdout is None:
            raise UserEndRefused("the helper requires input and output pipes")
        # A uid_t has at most ten decimal digits followed by LF.
        uid = _reported_uid(process.stdout.readline(11), caller)
        write_confirmation = process.stdin.write
        stage = "could not sample the cutoff"
        began = reader.now()
        stage = "could not send complete authorization"
        attempted = True
        if write_confirmation(_ACK) != len(_ACK):
            failures.append("short authorization write")
    except UserEndRefused as exc:
        failures.append(exc.diagnostic)
    except Exception:
        failures.append(stage)
    except BaseException:
        interrupted = True
        raise
    finally:
        if process is not None:
            _cleanup(process, failures, interrupted=interrupted)

    if not attempted:
        raise UserEndRefused(", ".join(failures))
    report = None
    try:
        snapshot = tuple(reader.of_user(uid))
        if any(record.uid != uid for record in snapshot):
            failures.append("process listing contains a different real UID")
        else:
            report = UserEndReport(uid, began, snapshot)
    except Exception:
        failures.append("could not observe the account processes")

    if failures:
        raise UserEndUncertain(", ".join(failures), report)
    return report
