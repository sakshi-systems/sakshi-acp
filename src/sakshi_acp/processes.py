"""Starting an agent process, optionally as another user, and ending every process it started."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Mapping, Sequence

ProcessRow = tuple[int, int, int]  # pid, parent pid, process group


@dataclass(frozen=True)
class RunAs:
    """A run-as prefix such as ``sudo -n -u <user> -H --``, with the PATH the agent's tools are on
    and a directory that user can enter, which the agent process starts in."""

    prefix: tuple[str, ...]
    path: str
    start_dir: str


def launch_argv(command: Sequence[str], run_as: RunAs | None, agent_env: Mapping[str, str] | None = None) -> list[str]:
    """The command that starts the agent. Under a run-as prefix, the agent-process environment is
    carried by the wrapper's ``env`` after ``PATH``, since the prefix resets the environment."""
    if run_as is None:
        return list(command)
    wrapped = f"cd {shlex.quote(run_as.start_dir)} && exec {shlex.join(command)}"
    assignments = [f"{key}={value}" for key, value in _checked(agent_env).items()]
    return [*run_as.prefix, "env", f"PATH={run_as.path}", *assignments, "/bin/sh", "-c", wrapped]


def spawn(command: Sequence[str], run_as: RunAs | None, agent_env: Mapping[str, str] | None) -> subprocess.Popen:
    """Start the agent in a process group of its own. Without a prefix, the agent-process environment
    is laid over the caller's."""
    env = None if run_as is not None or not agent_env else {**os.environ, **_checked(agent_env)}
    return subprocess.Popen(
        launch_argv(command, run_as, agent_env), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, bufsize=1, start_new_session=True, env=env)


def _checked(agent_env: Mapping[str, str] | None) -> dict[str, str]:
    env = dict(agent_env or {})
    for key in env:
        if not key or "=" in key or key.startswith("-") or any(ch.isspace() for ch in key):
            raise ValueError(f"not an environment variable name: {key!r}")
    return env


def list_processes() -> list[ProcessRow]:
    out = subprocess.run(["ps", "-ax", "-o", "pid=,ppid=,pgid="], capture_output=True, text=True,
                         check=True).stdout
    rows = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3 and all(part.isdigit() for part in parts):
            rows.append((int(parts[0]), int(parts[1]), int(parts[2])))
    return rows


def tree_under(root: int, rows: Sequence[ProcessRow]) -> list[ProcessRow]:
    """Every descendant of ``root``, found by parent links."""
    children: dict[int, list[ProcessRow]] = {}
    for row in rows:
        children.setdefault(row[1], []).append(row)
    found, todo = [], [root]
    while todo:
        for row in children.get(todo.pop(), []):
            found.append(row)
            todo.append(row[0])
    return found


def kill_as(run_as: RunAs | None, pids: Sequence[int], groups: Sequence[int]) -> None:
    """KILL processes and process groups as the agent's own user."""
    if not pids and not groups:
        return
    if run_as is None:
        for pid in pids:
            _signal(os.kill, pid)
        for group in groups:
            _signal(os.killpg, group)
        return
    targets = [str(pid) for pid in pids] + [f"-{group}" for group in groups]
    subprocess.run([*run_as.prefix, "/bin/kill", "-KILL", *targets], capture_output=True)


def _signal(send: Callable[[int, int], None], target: int) -> None:
    try:
        send(target, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


@dataclass
class Ending:
    """The measured order for ending an agent, with its two waits."""

    input_grace: float = 5.0
    term_grace: float = 5.0

    def end(self, process: subprocess.Popen, close_input: Callable[[], None], run_as: RunAs | None) -> None:
        """End the agent in the measured order.

        1. Close its input and wait. 2. Terminate the started process and wait. 3. Kill, as the
        agent's own user, every process found under the started process and every process group
        among them. 4. Only then kill the started process. The tree is read while the started
        process still stands: an agent whose wrapper died is no longer reachable through it.
        """
        found = tree_under(process.pid, list_processes())
        close_input()
        if not _wait(process, self.input_grace):
            _terminate(process)
            if not _wait(process, self.term_grace):
                found += tree_under(process.pid, list_processes())
        _kill_survivors(process, found, run_as)
        if process.poll() is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def still_ours(found: Sequence[ProcessRow], now: Sequence[ProcessRow], root: int) -> list[ProcessRow]:
    """The found processes that still run as found: the same process group, or a parent chain that
    still leads into what was found. A process id the system has since given to another process is
    left out."""
    found_pgid = {pid: pgid for pid, _, pgid in found}
    known = set(found_pgid) | {root}
    parent = {pid: ppid for pid, ppid, _ in now}
    kept = []
    for pid, ppid, pgid in now:
        if pid not in found_pgid:
            continue
        if pgid == found_pgid[pid] or _leads_into(ppid, parent, known):
            kept.append((pid, ppid, pgid))
    return kept


def _leads_into(pid: int, parent: dict[int, int], known: set[int]) -> bool:
    seen = set()
    while pid not in seen and pid > 1:
        if pid in known:
            return True
        seen.add(pid)
        pid = parent.get(pid, 0)
    return False


def _kill_survivors(process: subprocess.Popen, found: list[ProcessRow], run_as: RunAs | None) -> None:
    survivors = still_ours(found, list_processes(), process.pid)
    if not survivors:
        return
    pids = sorted({row[0] for row in survivors})
    groups = sorted({row[2] for row in survivors if row[2] != process.pid})
    kill_as(run_as, pids, groups)


def _terminate(process: subprocess.Popen) -> None:
    try:
        process.terminate()
    except ProcessLookupError:
        pass


def _wait(process: subprocess.Popen, grace: float) -> bool:
    step, waited = 0.1, 0.0
    while waited < grace:
        if process.poll() is not None:
            return True
        time.sleep(step)
        waited += step
    return process.poll() is not None
