"""JSON-RPC 2.0 over an agent process's standard input and output, one message per line."""

from __future__ import annotations

import json
import subprocess
import threading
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
    def from_wire(cls, error: dict) -> RpcError:
        return cls(error.get("code"), str(error.get("message", "")), error.get("data"))

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "data": self.data}


class ConnectionClosed(RpcError):
    """The agent's output ended while a request was waiting for its answer."""


@dataclass
class _Pending:
    done: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: RpcError | None = None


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
                 on_notification: NotificationHandler, stdout_claim: StdoutClaim | None = None) -> None:
        self.process = process
        self._on_request = on_request
        self._on_notification = on_notification
        self._write_lock = threading.Lock()
        self._lock = threading.Lock()
        self._pending: dict[int, _Pending] = {}
        self._next_id = 0
        self._closed = threading.Event()
        # A one-shot claim lets startup cleanup race a delayed reader safely.
        self._stdout_claim = stdout_claim if stdout_claim is not None else StdoutClaim()
        self._reader = threading.Thread(target=self._read, name="acp-reader", daemon=True)
        self._reader.start()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def request(self, method: str, params: dict) -> Any:
        """Send a request and wait, without a bound, for its answer."""
        with self._lock:
            if self._closed.is_set():
                raise ConnectionClosed(None, "the agent's output has ended")
            request_id = self._next_id
            self._next_id += 1
            pending = self._pending[request_id] = _Pending()
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        pending.done.wait()
        if pending.error is not None:
            raise pending.error
        return pending.result

    def notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def close_input(self) -> None:
        with self._write_lock:
            try:
                self.process.stdin.close()
            except OSError:
                pass

    def _send(self, message: dict) -> None:
        line = json.dumps(message) + "\n"
        with self._write_lock:
            try:
                self.process.stdin.write(line)
                self.process.stdin.flush()
            except (OSError, ValueError) as exc:
                raise ConnectionClosed(None, f"cannot write to the agent: {exc}") from None

    def _read(self) -> None:
        if not self._stdout_claim.claim_for_reader():
            return
        try:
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
            self._closed.set()
            with self._lock:
                waiting, self._pending = self._pending, {}
            for pending in waiting.values():
                pending.error = ConnectionClosed(None, "the agent's output ended before its answer")
                pending.done.set()
            self.process.stdout.close()

    def _dispatch(self, message: dict) -> None:
        method = message.get("method")
        if method is None:
            with self._lock:
                pending = self._pending.pop(message.get("id"), None)
            if pending is None:
                return
            if "error" in message:
                pending.error = RpcError.from_wire(message["error"] or {})
            else:
                pending.result = message.get("result")
            pending.done.set()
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
            self._send({"jsonrpc": "2.0", "id": message["id"], **answer})
        except ConnectionClosed:
            pass
