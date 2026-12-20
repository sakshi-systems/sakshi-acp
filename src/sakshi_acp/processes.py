"""Launching an agent and waiting for its child to exit."""

from __future__ import annotations

import math
import shlex
import subprocess
from dataclasses import dataclass
from typing import Callable, Mapping, Sequence

from .types import AgentNotEnded

CLEANUP_TIMEOUT = 5.0


@dataclass(frozen=True)
class RunAs:
    """A run-as prefix such as ``sudo -n -u <user> -H --``, with the PATH the agent's tools are on
    and a directory that user can enter, which the agent process starts in."""

    prefix: tuple[str, ...]
    path: str
    start_dir: str


def launch_argv(command: Sequence[str], run_as: RunAs | None, agent_env: Mapping[str, str] | None = None) -> list[str]:
    """Build the command that starts the agent.

    A run-as prefix controls which inherited values reach the wrapper. The wrapper's
    ``env`` sets ``PATH`` and then applies the supplied environment assignments.
    """
    if run_as is None:
        return list(command)
    wrapped = (
        '[ ! -t 0 ] && [ ! -t 1 ] && [ -p /dev/fd/0 ] && [ -p /dev/fd/1 ] || exit 1\n'
        f'CDPATH= cd {shlex.quote(run_as.start_dir)} || exit 1\n'
        f'exec {shlex.join(command)}'
    )
    assignments = [f"{key}={value}" for key, value in _checked(agent_env).items()]
    return [*run_as.prefix, "env", f"PATH={run_as.path}", *assignments, "/bin/sh", "-c", wrapped]


def spawn(command: Sequence[str], run_as: RunAs | None, agent_env: Mapping[str, str] | None) -> subprocess.Popen:
    env = None if run_as is not None or agent_env is None else _checked(agent_env)
    return subprocess.Popen(
        launch_argv(command, run_as, agent_env),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, bufsize=1, start_new_session=True, env=env)


def _checked(agent_env: Mapping[str, str] | None) -> dict[str, str]:
    env = {} if agent_env is None else dict(agent_env)
    for key in env:
        if not key or "=" in key or key.startswith("-") or any(ch.isspace() for ch in key):
            raise ValueError(f"not an environment variable name: {key!r}")
    return env


def _validate_grace(name: str, grace: float) -> None:
    if not math.isfinite(grace) or grace < 0:
        raise ValueError(f"{name} must be finite and nonnegative")


def _wait_started(process: subprocess.Popen, timeout: float) -> bool:
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return False
    return True


@dataclass
class Ending:
    """Wait after input closure and TERM before escalating to KILL."""

    input_grace: float = 5.0
    term_grace: float = 5.0

    def __post_init__(self) -> None:
        _validate_grace("input_grace", self.input_grace)
        _validate_grace("term_grace", self.term_grace)


class Shutdown:
    """Progress for one child, kept across serialized close attempts."""

    def __init__(self) -> None:
        self._helper: subprocess.Popen | None = None
        self._helper_dispatch_unrecorded = False
        self._final_wait_pending = False

    def end(self, process: subprocess.Popen, close_input: Callable[[], None],
            run_as: RunAs | None, ending: Ending, *, retry: Callable[[], None]) -> None:
        try:
            self._end(process, close_input, run_as, ending)
        except Exception as exc:
            raise AgentNotEnded(f"PID {process.pid}: {exc}", retry) from exc

    def _end(self, process: subprocess.Popen, close_input: Callable[[], None],
             run_as: RunAs | None, ending: Ending) -> None:
        if self._helper_dispatch_unrecorded and self._helper is None:
            raise RuntimeError("run-as KILL helper dispatch has no recorded handle")

        if self._helper is None and not self._final_wait_pending:
            input_grace, term_grace = ending.input_grace, ending.term_grace
            _validate_grace("input_grace", input_grace)
            _validate_grace("term_grace", term_grace)
            close_input()
            if _wait_started(process, input_grace):
                return
            process.terminate()
            if _wait_started(process, term_grace):
                return
            if run_as is None:
                process.kill()
                self._final_wait_pending = True
            else:
                pid = process.pid
                if type(pid) is not int or pid < 2:
                    raise ValueError("invalid process group ID")
                argv = [*run_as.prefix, "/bin/kill", "-KILL", "--", f"-{pid}"]
                # Terminal Ctrl-C can interrupt close without interrupting the helper.
                self._helper_dispatch_unrecorded = True
                self._helper = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )

        if self._helper is not None:
            self._helper_dispatch_unrecorded = False
            # Reaping the leader before the helper exits could free its group ID for reuse.
            try:
                status = self._helper.wait(timeout=CLEANUP_TIMEOUT)
            except subprocess.TimeoutExpired:
                raise RuntimeError("run-as KILL helper timed out") from None
            if status == 0:
                self._final_wait_pending = True
            self._helper = None
            if status != 0:
                raise RuntimeError(f"run-as KILL helper exited with status {status}")

        if not _wait_started(process, CLEANUP_TIMEOUT):
            raise RuntimeError("timed out reaping the started process")
