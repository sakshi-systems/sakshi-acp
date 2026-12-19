"""An agent process and the sessions it holds."""

from __future__ import annotations

import subprocess
import threading
import time
from concurrent.futures import Future
from typing import Any, Callable, Sequence

from . import permissions
from .agents import AgentProfile, profile
from .platforms import ProcessRecord, process_reader
from .processes import (LAUNCH_TIMEOUT, Ending, RunAs, acknowledge_launch, launch_record, spawn,
                        stop_unverified_launch)
from .rpc import Connection, ConnectionClosed, RpcError, StdoutClaim
from .types import AgentNotEnded, Fault, Given, SakshiAcpError, StartRefused, ToolCall, TurnResult

UpdateHandler = Callable[[dict], None]
PROTOCOL_VERSION = 1


def start(agent: str, *, run_as: RunAs | None = None, agent_env: dict[str, str] | None = None,
          command: Sequence[str] | None = None, ending: Ending | None = None) -> Agent:
    """Start an agent process by the agent's name and open the protocol with it.

    ``command`` replaces the agent's usual start command. ``agent_env`` is the agent-process environment,
    the per-process configuration of the agent; it crosses a run-as prefix through the launch wrapper.
    """
    return Agent(profile(agent), run_as=run_as, agent_env=agent_env, command=command, ending=Ending() if ending is None else ending)


class Agent:
    """One running agent process. It may hold several sessions."""

    def __init__(self, agent_profile: AgentProfile, *, run_as: RunAs | None, agent_env: dict[str, str] | None,
                 command: Sequence[str] | None, ending: Ending) -> None:
        self.profile = agent_profile
        self.run_as = run_as
        self.quota: dict | None = None
        self._ending = ending
        self._sessions: dict[str, Session] = {}
        self._end_lock = threading.Lock()
        self._ended = False
        self._process_record: ProcessRecord | None = None
        self._process_reader = process_reader()
        self._stdout_claim = StdoutClaim()
        self._launch: Future[subprocess.Popen] = Future()
        initializing = False
        try:
            self.process = spawn(command or agent_profile.command, run_as, agent_env, launch=self._launch)
            deadline = time.monotonic() + LAUNCH_TIMEOUT if run_as is not None else None
            self._process_record = launch_record(self.process, self._process_reader, deadline)
            if deadline is not None:
                acknowledge_launch(self.process, deadline)
            self.connection = Connection(self.process, self._on_request, self._on_notification,
                                         self._stdout_claim)
            initializing = True
            self.info = self.connection.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                "clientInfo": {"name": "sakshi-acp", "version": "0.1.0"},
            })
        except BaseException as exc:
            try:
                self.close()
            except AgentNotEnded as cleanup:
                raise cleanup from exc
            except BaseException as cleanup:
                raise AgentNotEnded(f"cleanup failed: {cleanup}", self.close) from exc
            if initializing and isinstance(exc, RpcError):
                raise StartRefused("initialize", exc.as_dict()) from None
            raise

    def _recover_launch(self) -> bool:
        # Cancel before creation, or recover the worker's eventual child.
        while True:
            try:
                if self._launch.cancel() or self._launch.exception() is not None:
                    return False
                self.process = self._launch.result()
                return True
            except KeyboardInterrupt:
                continue

    @property
    def process_record(self) -> ProcessRecord | None:
        """The original verified identity of the agent process."""
        return self._process_record

    def __enter__(self) -> Agent:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def ended(self) -> bool:
        return self._ended

    def new_session(self, cwd: str, *, model: str, effort: str, given: Given = Given(),
                    on_update: UpdateHandler | None = None) -> Session:
        """Start a session in ``cwd``. A value of ``given`` the agent cannot set per session is refused
        before the agent is asked; a refusal by the agent raises ``StartRefused``."""
        params = self.profile.session_params(given)
        try:
            result = self.connection.request(
                "session/new", {"cwd": cwd, "mcpServers": list(given.mcp_servers), **params})
        except RpcError as exc:
            raise StartRefused("session/new", exc.as_dict()) from None
        session = Session(self, result["sessionId"], given, on_update)
        self._sessions[session.id] = session
        session._configure(result, model, effort)
        return session

    def load_session(self, session_id: str, cwd: str, *, model: str, effort: str, given: Given = Given(),
                     on_update: UpdateHandler | None = None) -> Session:
        """Load a session by its id in the same working directory it was started in. An id the agent
        does not know is a ``Fault``."""
        params = self.profile.session_params(given)
        session = Session(self, session_id, given, on_update)
        self._sessions[session_id] = session
        try:
            result = self.connection.request("session/load", {
                "sessionId": session_id, "cwd": cwd, "mcpServers": list(given.mcp_servers), **params})
        except RpcError as exc:
            del self._sessions[session_id]
            raise self.fault(exc, []) from None
        session._configure(result or {}, model, effort)
        return session

    def close(self) -> None:
        """Close input and prove the recorded agent has exited."""
        with self._end_lock:
            if self._ended:
                return
            if not hasattr(self, "process") and not self._recover_launch():
                self._ended = True
                return
            if self._process_record is None:
                try:
                    stop_unverified_launch(self.process,
                                           getattr(self._ending, "input_grace", Ending.input_grace),
                                           getattr(self._ending, "term_grace", Ending.term_grace))
                except Exception as exc:
                    raise AgentNotEnded(f"could not reap unverified launch: {exc}", self.close) from exc
            else:
                connection = getattr(self, "connection", None)
                close_input = self.process.stdin.close if connection is None else connection.close_input
                self._ending.end(self.process, close_input, self.run_as, self._process_reader,
                                 self._process_record, retry=self.close)
                if connection is None and self._stdout_claim.claim_for_cleanup():
                    try:
                        self.process.stdout.close()
                    except Exception as exc:
                        raise AgentNotEnded(f"could not close launch stdout: {exc}", self.close) from exc
            self._ended = True

    def fault(self, error: RpcError, tool_calls: list[ToolCall]) -> Fault:
        return Fault(self.profile.fault_kind(error), error.as_dict(), tool_calls, self.profile.resets_at(error))

    def _on_request(self, method: str, params: dict) -> Any:
        if method == "session/request_permission":
            session = self._sessions.get(params.get("sessionId"))
            given = session.given if session else Given()
            return permissions.answer(params, given.allowed_tools, given.denied_tools)
        raise RpcError(-32601, f"{method} is not offered by this client")

    def _on_notification(self, method: str, params: dict) -> None:
        if method == "quota/status_update":
            self.quota = params
        elif method == "session/update":
            session = self._sessions.get(params.get("sessionId"))
            if session is not None:
                session._on_update(params.get("update") or {})


class Session:
    """One conversation with the agent, rooted in one working directory."""

    def __init__(self, agent: Agent, session_id: str, given: Given, on_update: UpdateHandler | None) -> None:
        self.agent = agent
        self.id = session_id
        self.given = given
        self.on_update = on_update
        self.models: list[str] = []
        self.efforts: list[str] = []
        self._turn: _Turn | None = None
        self._turn_lock = threading.Lock()

    def prompt(self, text: str) -> TurnResult:
        """Run one turn and wait for it to end, without a bound of the library's own. A failed turn
        raises ``Fault``."""
        turn = _Turn()
        with self._turn_lock:
            if self._turn is not None:
                raise SakshiAcpError("a turn is already running in this session")
            self._turn = turn
        try:
            result = self.agent.connection.request(
                "session/prompt", {"sessionId": self.id, "prompt": [{"type": "text", "text": text}]})
        except RpcError as exc:
            raise self.agent.fault(exc, turn.calls()) from None
        finally:
            with self._turn_lock:
                self._turn = None
            turn.done.set()
        return TurnResult(text="".join(turn.text), stop_reason=result.get("stopReason"),
                          usage=result.get("usage"), quota=self.agent.quota, tool_calls=turn.calls(),
                          cost=turn.cost)

    def cancel(self, grace: float = 10.0) -> bool:
        """Cancel the running turn. If the agent does not end it within ``grace`` seconds, the agent is
        ended, and the session must be loaded anew by its id. Returns whether the agent acknowledged."""
        with self._turn_lock:
            turn = self._turn
        if turn is None:
            return True
        try:
            self.agent.connection.notify("session/cancel", {"sessionId": self.id})
        except ConnectionClosed:
            pass
        if turn.done.wait(grace):
            return True
        self.agent.close()
        return False

    def _configure(self, result: dict, model: str, effort: str) -> None:
        options = {option.get("id"): option for option in result.get("configOptions") or []}
        self.models = _values(options.get(self.agent.profile.model_option))
        self.efforts = _values(options.get(self.agent.profile.effort_option))
        steps = (("session/set_mode", {"modeId": self.agent.profile.mode(self.given)}),
                 ("session/set_config_option", {"configId": self.agent.profile.model_option, "value": model}),
                 ("session/set_config_option", {"configId": self.agent.profile.effort_option, "value": effort}))
        for method, params in steps:
            try:
                self.agent.connection.request(method, {"sessionId": self.id, **params})
            except RpcError as exc:
                raise StartRefused(f"{method} {params}", exc.as_dict()) from None

    def _on_update(self, update: dict) -> None:
        with self._turn_lock:
            turn = self._turn
        if turn is not None:
            turn.record(update)
        if self.on_update is not None:
            self.on_update(update)


class _Turn:
    def __init__(self) -> None:
        self.text: list[str] = []
        self.cost: dict | None = None
        self.done = threading.Event()
        self._calls: dict[str, ToolCall] = {}

    def record(self, update: dict) -> None:
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            if content.get("type") == "text":
                self.text.append(content.get("text", ""))
        elif kind in ("tool_call", "tool_call_update"):
            self._record_call(update)
        elif kind == "usage_update" and update.get("cost") is not None:
            self.cost = update["cost"]

    def _record_call(self, update: dict) -> None:
        call_id = update.get("toolCallId")
        if not call_id:
            return
        name, kind = update.get("name"), update.get("kind")
        call = self._calls.get(call_id)
        if call is None:
            call = self._calls[call_id] = ToolCall(call_id, name, kind)
        if call.name is None:
            call.name = name
        if call.kind is None:
            call.kind = kind
        if update.get("title"):
            call.title = update["title"]
        if update.get("status"):
            call.status = update["status"]

    def calls(self) -> list[ToolCall]:
        return list(self._calls.values())


def _values(option: dict | None) -> list[str]:
    if not option:
        return []
    return [entry["value"] for entry in option.get("options") or [] if isinstance(entry, dict) and "value" in entry]
