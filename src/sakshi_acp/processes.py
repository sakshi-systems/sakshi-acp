"""Launching an agent and proving the recorded process has exited."""

from __future__ import annotations

import math
import os
import select
import shlex
import signal
import subprocess
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Callable, Mapping, Sequence, TypeVar

from .platforms import ProcessReaderProtocol, ProcessRecord
from .types import AgentNotEnded, StartRefused

LAUNCH_TIMEOUT = 5.0
CLEANUP_TIMEOUT = 5.0
_LaunchResult = TypeVar("_LaunchResult")


@dataclass(frozen=True)
class RunAs:
    """A run-as prefix such as ``sudo -n -u <user> -H --``, with the PATH the agent's tools are on
    and a directory that user can enter, which the agent process starts in."""

    prefix: tuple[str, ...]
    path: str
    start_dir: str
    expected_uid: int | None = None


def launch_argv(command: Sequence[str], run_as: RunAs | None, agent_env: Mapping[str, str] | None = None) -> list[str]:
    """The command that starts the agent. Under a run-as prefix, the agent-process environment is
    carried by the wrapper's ``env`` after ``PATH``, since the prefix resets the environment."""
    if run_as is None:
        return list(command)
    wrapped = (
        '[ ! -t 0 ] && [ ! -t 1 ] && [ -p /dev/fd/0 ] && [ -p /dev/fd/1 ] || exit 1\n'
        f'CDPATH= cd {shlex.quote(run_as.start_dir)} || exit 1\n'
        'printf "%s\\n" "$$" || exit 1\n'
        # Read one byte at a time and inspect its hex value, including NUL.
        'ack=start\n'
        'while :; do\n'
        '    set -- $(/bin/dd bs=1 count=1 2>/dev/null | /usr/bin/od -An -tx1)\n'
        '    [ "$#" -eq 1 ] || exit 1\n'
        '    case "$ack:$1" in\n'
        '        start:67) ack=g ;;\n'
        '        g:6f) ack=go ;;\n'
        '        go:0a) break ;;\n'
        '        *:0a) exit 1 ;;\n'
        '        *) ack=invalid ;;\n'
        '    esac\n'
        'done\n'
        f'exec {shlex.join(command)}'
    )
    assignments = [f"{key}={value}" for key, value in _checked(agent_env).items()]
    return [*run_as.prefix, "env", f"PATH={run_as.path}", *assignments, "/bin/sh", "-c", wrapped]


def spawn(command: Sequence[str], run_as: RunAs | None, agent_env: Mapping[str, str] | None, *,
          launch: Future[subprocess.Popen]) -> subprocess.Popen:
    """Create and publish the handle together, outside the interruptible caller."""
    env = None if run_as is not None or not agent_env else {**os.environ, **_checked(agent_env)}
    return _spawn_argv(launch_argv(command, run_as, agent_env), launch=launch, env=env,
                       text=True, bufsize=1, capture=lambda process: process)


def _spawn_argv(argv: Sequence[str], *, launch: Future[_LaunchResult], env: Mapping[str, str] | None,
                text: bool, bufsize: int, capture: Callable[[subprocess.Popen], _LaunchResult]) -> _LaunchResult:
    def create() -> None:
        if not launch.set_running_or_notify_cancel():
            return
        try:
            process = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=text, bufsize=bufsize, start_new_session=True, env=env)
        except BaseException as exc:
            launch.set_exception(exc)
        else:
            launch.set_result(capture(process))

    threading.Thread(target=create, name="acp-launch").start()
    return launch.result()


def _recover_launch(launch: Future[_LaunchResult]) -> _LaunchResult | None:
    """Cancel before creation or retain ownership until the worker publishes its result."""
    while True:
        try:
            if launch.cancel() or launch.exception() is not None:
                return None
            return launch.result()
        except KeyboardInterrupt:
            continue


def _checked(agent_env: Mapping[str, str] | None) -> dict[str, str]:
    env = dict(agent_env or {})
    for key in env:
        if not key or "=" in key or key.startswith("-") or any(ch.isspace() for ch in key):
            raise ValueError(f"not an environment variable name: {key!r}")
    return env


def _refuse_launch(message: str) -> StartRefused:
    return StartRefused("launch", {"message": message})


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _refuse_launch("timed out confirming the launch process")
    return remaining


def _poll_for(fd: int, event: int) -> select.poll:
    poller = select.poll()
    poller.register(fd, event)
    return poller


def _ready(poller: select.poll, deadline: float) -> None:
    if not poller.poll(math.ceil(_remaining(deadline) * 1000)):
        raise _refuse_launch("timed out confirming the launch process")
    _remaining(deadline)


def _check_report_end(fd: int, poller: select.poll) -> None:
    if poller.poll(0):
        if os.read(fd, 1):
            raise _refuse_launch("unexpected bytes after the PID report")
        raise _refuse_launch("launch output closed before acknowledgment")


def _reported_pid(fd: int, deadline: float) -> int:
    poller = _poll_for(fd, select.POLLIN)
    digits = bytearray()
    while True:
        _ready(poller, deadline)
        byte = os.read(fd, 1)
        if not byte:
            raise _refuse_launch("launch output closed before a complete PID report")
        if byte == b"\n":
            break
        if not b"0" <= byte <= b"9" or len(digits) == 10:
            raise _refuse_launch("invalid PID report")
        digits.extend(byte)
    if not digits or (pid := int(digits)) == 0:
        raise _refuse_launch("invalid PID report")
    _check_report_end(fd, poller)
    return pid


def launch_record(process: subprocess.Popen, reader: ProcessReaderProtocol,
                  deadline: float | None) -> ProcessRecord:
    """Record a direct launch or verify the process waiting for acknowledgment."""
    if deadline is None:
        record = reader.read(process.pid)
        if record is None or record.pid != process.pid or process.poll() is not None:
            raise _refuse_launch("started process has no live identity")
        return record

    try:
        pid = _reported_pid(process.stdout.fileno(), deadline)
        started = reader.read(process.pid)
        _remaining(deadline)
        if started is None or started.pid != process.pid or process.poll() is not None:
            raise _refuse_launch("started process has no live identity")

        candidate = started
        if pid != started.pid:
            children = reader.children(started.pid)
            _remaining(deadline)
            if len(children) != 1 or children[0].pid != pid or children[0].parent != started.pid:
                raise _refuse_launch("reported PID does not identify the sole direct child")
            candidate = children[0]
        verified = reader.read(pid)
        _remaining(deadline)
        if verified is None or verified != candidate or (pid != started.pid and verified.parent != started.pid):
            raise _refuse_launch("reported process changed during verification")
        current = reader.read(started.pid)
        _remaining(deadline)
        if current != started or process.poll() is not None:
            raise _refuse_launch("started process changed during verification")
        output = process.stdout.fileno()
        _check_report_end(output, _poll_for(output, select.POLLIN))
        return verified
    except StartRefused:
        raise
    except Exception:
        raise _refuse_launch("could not read the launch report or verify its process") from None


def acknowledge_launch(process: subprocess.Popen, deadline: float) -> None:
    """Release the verified shell without leaving a nonblocking stream for ACP."""
    try:
        fd = process.stdin.fileno()
        try:
            os.set_blocking(fd, False)
            _ready(_poll_for(fd, select.POLLOUT), deadline)
            output = process.stdout.fileno()
            _check_report_end(output, _poll_for(output, select.POLLIN))
            if process.poll() is not None:
                raise _refuse_launch("started process exited before acknowledgment")
            _remaining(deadline)
            if os.write(fd, b"go\n") != 3:
                raise _refuse_launch("could not send a complete launch acknowledgment")
        finally:
            os.set_blocking(fd, True)
    except (OSError, ValueError):
        raise _refuse_launch("could not send the launch acknowledgment") from None


def stop_unverified_launch(process: subprocess.Popen, input_grace: float, term_grace: float) -> None:
    """Close the launch pipes and reap the owned child using its handle."""
    try:
        try:
            process.stdin.close()
        finally:
            process.stdout.close()
    finally:
        if not _wait_started(process, input_grace):
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            if not _wait_started(process, term_grace):
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                _reap(process)


def _wait_started(process: subprocess.Popen, timeout: float) -> bool:
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return False
    return True


def _reap(process: subprocess.Popen) -> None:
    if not _wait_started(process, CLEANUP_TIMEOUT):
        raise RuntimeError("timed out reaping the started process")


def _agent_present(process: subprocess.Popen, reader: ProcessReaderProtocol, record: ProcessRecord) -> bool:
    process.poll()
    return reader.read(record.pid) == record


def _wait_for_exit(process: subprocess.Popen, reader: ProcessReaderProtocol, record: ProcessRecord,
                   grace: float) -> bool:
    deadline = time.monotonic() + grace
    while _agent_present(process, reader, record):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.1, remaining))
    return True


def _kill_agent(pid: int, run_as: RunAs | None) -> None:
    if run_as is None:
        os.kill(pid, signal.SIGKILL)
        return
    try:
        subprocess.run([*run_as.prefix, "/bin/kill", "-KILL", str(pid)], check=True,
                       timeout=CLEANUP_TIMEOUT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"run-as KILL helper exited with status {exc.returncode}") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError("run-as KILL helper timed out") from None
    except OSError as exc:
        raise RuntimeError(f"could not run the KILL helper (errno {exc.errno})") from None


@dataclass
class Ending:
    """Wait after input closure and TERM before using KILL on the recorded process."""

    input_grace: float = 5.0
    term_grace: float = 5.0

    def end(self, process: subprocess.Popen, close_input: Callable[[], None], run_as: RunAs | None,
            reader: ProcessReaderProtocol, record: ProcessRecord, *, retry: Callable[[], None]) -> None:
        try:
            if record.pid <= 0:
                raise ValueError("recorded PID must be positive")
            self._end(process, close_input, run_as, reader, record)
        except Exception as exc:
            raise AgentNotEnded(f"PID {record.pid}: {exc}", retry) from exc

    def _end(self, process: subprocess.Popen, close_input: Callable[[], None], run_as: RunAs | None,
             reader: ProcessReaderProtocol, record: ProcessRecord) -> None:
        close_input()
        if not _wait_for_exit(process, reader, record, self.input_grace):
            if _agent_present(process, reader, record) and process.poll() is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    # The wrapper can disappear while its child stays alive.
                    pass
            if not _wait_for_exit(process, reader, record, self.term_grace):
                if _agent_present(process, reader, record):
                    try:
                        _kill_agent(record.pid, run_as)
                    except ProcessLookupError:
                        # The signal result alone is not evidence that the recorded process is gone.
                        pass
                    if not _wait_for_exit(process, reader, record, CLEANUP_TIMEOUT):
                        raise RuntimeError("timed out proving the recorded process exited")
        _reap(process)
