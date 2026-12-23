"""JSON-RPC 2.0 over an agent process's standard input and output, one message per line."""

from __future__ import annotations

import json
import os
import select
import subprocess
import threading
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, Callable, Iterator, Literal

from .types import CancelNotSent, SakshiAcpError

RequestHandler = Callable[[str, dict], Any]
NotificationHandler = Callable[[str, dict], None]


@dataclass
class RpcError(Exception):
    """An error response, kept exactly as the agent sent it."""

    code: int | None
    message: str
    data: Any = None
    _wire_error: dict | None = field(default=None, init=False, repr=False, compare=False)

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    @classmethod
    def from_wire(cls, error: Any) -> RpcError:
        if (not isinstance(error, dict) or type(error.get("code")) is not int
                or not isinstance(error.get("message"), str)):
            raise ValueError("malformed JSON-RPC error")
        decoded = cls(error["code"], error["message"], error.get("data"))
        decoded._wire_error = error
        return decoded

    def as_dict(self) -> dict:
        if self._wire_error is not None:
            return self._wire_error
        return {"code": self.code, "message": self.message, "data": self.data}


class ConnectionClosed(RpcError):
    """The connection ended before the operation completed."""


class RequestTimeout(TimeoutError):
    """The deadline expired while waiting for a request's answer."""


@dataclass
class _Pending:
    session_id: str | None = None
    owner: object | None = None
    done: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: RpcError | None = None


@dataclass
class _Frame:
    data: memoryview
    cancel_target: _Pending | None = None
    offset: int = 0
    done: threading.Event = field(default_factory=threading.Event)
    error: ConnectionClosed | None = None


class Connection:
    """A JSON-RPC peer over a running process.

    Requests from the agent go to ``on_request``, whose return value is the result
    (an ``RpcError`` it raises becomes the error answer); notifications go to
    ``on_notification``. Both run on the reader thread.
    """

    def __init__(self, process: subprocess.Popen, on_request: RequestHandler,
                 on_notification: NotificationHandler, *, start_workers: bool = True) -> None:
        self.process = process
        self._on_request = on_request
        self._on_notification = on_notification
        self._lock = threading.Lock()
        self._ready = threading.Condition(self._lock)
        self._pending: dict[int, _Pending] = {}
        self._prompts: dict[str, _Pending] = {}
        self._outgoing: deque[_Frame] = deque()
        self._next_id = 0
        self._failure: str | None = None
        self._stdin_fd: int | None = None
        self._stdout_owner: Literal["reader", "cleanup"] | None = None
        self._reader = threading.Thread(target=self._read, name="acp-reader", daemon=True)
        self._writer = threading.Thread(target=self._write, name="acp-writer", daemon=True)
        if start_workers:
            try:
                self.start_workers()
            except BaseException:
                try:
                    self.close_input()
                finally:
                    self.close_stdout()
                raise

    def start_workers(self) -> None:
        with self._lock:
            self._check_open()
            fd = self.process.stdin.fileno()
            os.set_blocking(fd, False)
            self._stdin_fd = fd
        self._writer.start()
        self._reader.start()

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._failure is not None

    def check_request_thread(self) -> None:
        if threading.current_thread() is self._reader:
            raise SakshiAcpError("a synchronous request cannot run on its connection's reader")

    def request(self, method: str, params: dict, *, prompt_owner: object | None = None,
                deadline: float | None = None) -> Any:
        """Send a request and wait for its answer, with an optional monotonic deadline."""
        self.check_request_thread()
        session_id = params["sessionId"] if prompt_owner is not None else None
        with self._lock:
            self._check_open()
            request_id = self._next_id
            self._next_id += 1
        pending = _Pending()
        pending.session_id = session_id
        pending.owner = prompt_owner
        self._admit({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
                    request=(request_id, pending))
        if deadline is None:
            pending.done.wait()
        else:
            while True:
                remaining = max(0.0, deadline - monotonic())
                delay = min(remaining, threading.TIMEOUT_MAX)
                if pending.done.wait(delay):
                    break
                if delay == remaining:
                    raise RequestTimeout(f"timed out waiting for {method}")
        if pending.error is not None:
            raise pending.error
        return pending.result

    @contextmanager
    def active_prompt(self, session_id: str | None) -> Iterator[object | None]:
        """Keep the selected prompt active while the session accounts for an update."""
        with self._lock:
            pending = self._prompts.get(session_id)
            yield pending.owner if pending is not None else None

    def _retire_prompt(self, pending: _Pending) -> None:
        session_id = pending.session_id
        if session_id is not None and self._prompts.get(session_id) is pending:
            del self._prompts[session_id]

    def cancel_prompt(self, session_id: str, owns_prompt: Callable[[object], bool]) -> None:
        """Queue cancellation for the session without waiting for it to be written.

        With an outstanding prompt, queue cancellation for that prompt if its owner matches, and
        otherwise send nothing. With none outstanding, queue a cancellation with no target, ahead of
        every later prompt. Either way, look again once the message is encoded, and queue it only if
        the target is still the outstanding prompt, or there is still none.
        """
        with self._lock:
            self._check_cancel_open()
            target = self._prompts.get(session_id)
            if target is not None and not owns_prompt(target.owner):
                return

        data = _encode({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}})
        frame = _Frame(memoryview(data), cancel_target=target)
        with self._ready:
            self._check_cancel_open()
            if self._prompts.get(session_id) is target:
                self._ready.notify()
                self._outgoing.append(frame)

    def _check_cancel_open(self) -> None:
        if self._failure is not None:
            raise CancelNotSent(self._failure)

    def notify(self, method: str, params: dict) -> None:
        frame = self._admit({"jsonrpc": "2.0", "method": method, "params": params})
        frame.done.wait()
        if frame.error is not None:
            raise frame.error

    def _admit(self, message: dict, *, request: tuple[int, _Pending] | None = None) -> _Frame:
        frame = _Frame(memoryview(_encode(message)))
        request_id, pending = request if request is not None else (None, None)
        with self._ready:
            self._check_open()
            if pending is not None and pending.session_id in self._prompts:
                raise SakshiAcpError("a turn is already running in this session")
            try:
                if pending is not None:
                    if pending.session_id is not None:
                        self._prompts[pending.session_id] = pending
                    self._pending[request_id] = pending
                self._outgoing.append(frame)
                self._ready.notify()
            except BaseException:
                if self._outgoing and self._outgoing[-1] is frame:
                    self._outgoing.pop()
                if pending is not None:
                    if self._pending.get(request_id) is pending:
                        del self._pending[request_id]
                    self._retire_prompt(pending)
                raise
        return frame

    def close_input(self) -> None:
        self._terminate("the agent's input was closed")

    def close_stdout(self) -> None:
        """Close stdout if the reader has not taken responsibility for it."""
        with self._lock:
            if self._stdout_owner == "reader":
                return
            self._stdout_owner = "cleanup"
        self.process.stdout.close()

    def _check_open(self) -> None:
        if self._failure is not None:
            raise ConnectionClosed(None, self._failure)

    def _terminate(self, reason: str) -> None:
        with self._ready:
            self._terminate_locked(reason)

    def _terminate_locked(self, reason: str) -> None:
        if self._failure is None:
            self._failure = reason
        self._stdin_fd = None
        self._prompts.clear()
        for pending in self._pending.values():
            if not pending.done.is_set():
                pending.error = ConnectionClosed(None, self._failure)
                pending.done.set()
        self._pending.clear()
        for frame in self._outgoing:
            if not frame.done.is_set():
                frame.error = ConnectionClosed(None, self._failure)
                frame.done.set()
        self._outgoing.clear()
        self._ready.notify_all()
        # Retry an interrupted close through the stream that still owns stdin.
        if not self.process.stdin.closed:
            try:
                self.process.stdin.close()
            except OSError:
                if not self.process.stdin.closed:
                    raise

    def _write(self) -> None:
        with self._lock:
            fd = self._stdin_fd
            if fd is None:
                return
        try:
            poller = select.poll()
            poller.register(fd, select.POLLOUT)
            while True:
                with self._ready:
                    self._ready.wait_for(lambda: self._failure is not None or self._outgoing)
                    if self._failure is not None:
                        return
                    frame = self._outgoing[0]
                events = poller.poll(100)
                if not events:
                    continue
                with self._lock:
                    if self._failure is not None or self._stdin_fd != fd or self._outgoing[0] is not frame:
                        continue
                    _, flags = events[0]
                    if flags & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
                        self._terminate_locked("cannot write to the agent: agent input pipe is unavailable")
                        return
                    if not flags & select.POLLOUT:
                        continue
                    if (frame.offset == 0 and frame.cancel_target is not None
                            and self._prompts.get(frame.cancel_target.session_id) is not frame.cancel_target):
                        self._outgoing.popleft()
                        del frame
                        continue
                    try:
                        written = os.write(fd, frame.data[frame.offset:])
                    except (BlockingIOError, InterruptedError):
                        continue
                    except OSError as exc:
                        self._terminate_locked(f"cannot write to the agent: {exc}")
                        return
                    if written == 0:
                        self._terminate_locked("cannot write to the agent: zero-byte write to agent input")
                        return
                    frame.offset += written
                    if frame.offset == len(frame.data):
                        frame.done.set()
                        self._outgoing.popleft()
                        del frame
        except Exception as exc:
            self._terminate(f"cannot write to the agent: {exc}")

    def _read(self) -> None:
        with self._lock:
            if self._stdout_owner is not None:
                return
            self._stdout_owner = "reader"
            terminal = self._failure is not None
        try:
            if terminal:
                return
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self._dispatch(message)
        except (OSError, ValueError):
            pass
        finally:
            try:
                self._terminate("the agent's output ended before the operation completed")
            finally:
                self.process.stdout.close()

    def _dispatch(self, message: dict) -> None:
        method = message.get("method")
        if method is None:
            self._accept_response(message)
            return
        params = message.get("params") or {}
        if "id" not in message:
            try:
                self._on_notification(method, params)
            except Exception:
                pass
            return
        try:
            result = self._on_request(method, params)
        except RpcError as exc:
            answer = {"error": {"code": exc.code, "message": exc.message}}
        except Exception:
            answer = {"error": {"code": -32603, "message": "Internal error"}}
        else:
            answer = {"result": result}
        try:
            self._admit({"jsonrpc": "2.0", "id": message["id"], **answer})
        except ConnectionClosed:
            pass

    def _accept_response(self, message: dict) -> None:
        request_id = message.get("id")
        if type(request_id) is not int:
            return
        with self._lock:
            pending = self._pending.get(request_id)
        if pending is None:
            return

        result = None
        error = None
        try:
            if ("result" in message) == ("error" in message):
                raise ValueError("a JSON-RPC response must have exactly one outcome")
            if "error" in message:
                error = RpcError.from_wire(message["error"])
            else:
                result = message["result"]
        except ValueError as exc:
            error = RpcError(None, str(exc))

        with self._lock:
            if self._pending.get(request_id) is pending:
                pending.result = result
                pending.error = error
                del self._pending[request_id]
                self._retire_prompt(pending)
                pending.done.set()


def _encode(message: dict) -> bytes:
    return (json.dumps(message) + "\n").encode("utf-8")
