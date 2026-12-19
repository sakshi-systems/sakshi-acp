"""JSON-RPC 2.0 over an agent process's standard input and output, one message per line."""

from __future__ import annotations

import json
import os
import select
import subprocess
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

RequestHandler = Callable[[str, dict], Any]
NotificationHandler = Callable[[str, dict], None]


@dataclass
class RpcError(Exception):
    """An error response, kept exactly as the agent sent it."""

    code: int | None
    message: str
    data: Any = None

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    @classmethod
    def from_wire(cls, error: Any) -> RpcError:
        if (not isinstance(error, dict) or type(error.get("code")) is not int
                or not isinstance(error.get("message"), str)):
            raise ValueError("malformed JSON-RPC error")
        return cls(error["code"], error["message"], error.get("data"))

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "data": self.data}


class ConnectionClosed(RpcError):
    """The connection ended before the operation completed."""


@dataclass
class _Pending:
    done: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: RpcError | None = None


@dataclass
class _Frame:
    data: memoryview
    offset: int = 0
    done: threading.Event = field(default_factory=threading.Event)
    error: ConnectionClosed | None = None


class StdoutClaim:
    """Assign stdout to the reader or to startup cleanup."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner: Literal["reader", "cleanup"] | None = None

    def claim_for_reader(self) -> bool:
        with self._lock:
            if self._owner is not None:
                return False
            self._owner = "reader"
            return True

    def claim_for_cleanup(self) -> bool:
        with self._lock:
            if self._owner == "reader":
                return False
            self._owner = "cleanup"
            return True


class Connection:
    """A JSON-RPC peer over a running process.

    Requests from the agent go to ``on_request``, whose return value is the result
    (an ``RpcError`` it raises becomes the error answer); notifications go to
    ``on_notification``. Both run on the reader thread.
    """

    def __init__(self, process: subprocess.Popen, on_request: RequestHandler,
                 on_notification: NotificationHandler, stdout_claim: StdoutClaim | None = None,
                 *, start_workers: bool = True) -> None:
        self.process = process
        self._on_request = on_request
        self._on_notification = on_notification
        self._lock = threading.Lock()
        self._ready = threading.Condition(self._lock)
        self._pending: dict[int, _Pending] = {}
        self._outgoing: deque[_Frame] = deque()
        self._next_id = 0
        self._failure: str | None = None
        self._stdin_fd: int | None = None
        # A one-shot claim lets startup cleanup race a delayed reader safely.
        self._stdout_claim = stdout_claim if stdout_claim is not None else StdoutClaim()
        self._reader = threading.Thread(target=self._read, name="acp-reader", daemon=True)
        self._writer = threading.Thread(target=self._write, name="acp-writer", daemon=True)
        if start_workers:
            try:
                self._start_workers()
            except BaseException:
                try:
                    self.close_input()
                finally:
                    if self._stdout_claim.claim_for_cleanup():
                        self.process.stdout.close()
                raise

    def _start_workers(self) -> None:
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

    def request(self, method: str, params: dict) -> Any:
        """Send a request and wait, without a bound, for its answer."""
        with self._lock:
            self._check_open()
            request_id = self._next_id
            self._next_id += 1
        pending = _Pending()
        self._admit({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
                    request=(request_id, pending))
        pending.done.wait()
        if pending.error is not None:
            raise pending.error
        return pending.result

    def notify(self, method: str, params: dict) -> None:
        frame = self._admit({"jsonrpc": "2.0", "method": method, "params": params})
        frame.done.wait()
        if frame.error is not None:
            raise frame.error

    def _admit(self, message: dict, *, request: tuple[int, _Pending] | None = None) -> _Frame:
        frame = _Frame(memoryview((json.dumps(message) + "\n").encode("utf-8")))
        with self._ready:
            self._check_open()
            try:
                if request is not None:
                    request_id, pending = request
                    self._pending[request_id] = pending
                self._outgoing.append(frame)
                self._ready.notify()
            except BaseException:
                if self._outgoing and self._outgoing[-1] is frame:
                    self._outgoing.pop()
                if request is not None:
                    self._pending.pop(request[0], None)
                raise
        return frame

    def close_input(self) -> None:
        self._terminate("the agent's input was closed")

    def _check_open(self) -> None:
        if self._failure is not None:
            raise ConnectionClosed(None, self._failure)

    def _terminate(self, reason: str) -> None:
        with self._ready:
            if self._failure is None:
                self._failure = reason
            self._stdin_fd = None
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
                        raise OSError("agent input pipe is unavailable")
                    if not flags & select.POLLOUT:
                        continue
                    try:
                        written = os.write(fd, frame.data[frame.offset:])
                    except (BlockingIOError, InterruptedError):
                        continue
                    if written == 0:
                        raise OSError("zero-byte write to agent input")
                    frame.offset += written
                    if frame.offset == len(frame.data):
                        frame.done.set()
                        self._outgoing.popleft()
                        del frame
        except Exception as exc:
            self._terminate(f"cannot write to the agent: {exc}")

    def _read(self) -> None:
        with self._lock:
            if not self._stdout_claim.claim_for_reader():
                return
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
            self._on_notification(method, params)
            return
        try:
            answer = {"result": self._on_request(method, params)}
        except RpcError as exc:
            answer = {"error": {"code": exc.code, "message": exc.message}}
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
                pending.done.set()
                del self._pending[request_id]
