"""An agent process and the sessions it holds."""

from __future__ import annotations

import math
import threading
from contextlib import contextmanager
from copy import deepcopy
from time import monotonic
from typing import Any, Callable, Iterator, Sequence, cast

from . import permissions
from .agents import AgentProfile, profile
from .platforms import check_platform
from .processes import Ending, RunAs, Shutdown, spawn
from .rpc import Connection, RequestTimeout, RpcError
from .types import AgentNotEnded, Fault, Given, StartRefused, ToolCall, TurnResult

UpdateHandler = Callable[[dict], None]
PROTOCOL_VERSION = 1


def start(agent: str, *, run_as: RunAs | None = None, agent_env: dict[str, str] | None = None,
          command: Sequence[str] | None = None, ending: Ending | None = None,
          timeout: float | None = None) -> Agent:
    """Start an agent process by the agent's name and open the protocol with it.

    ``command`` replaces the agent's usual start command. On a direct launch, omitting ``agent_env``
    or passing ``None`` inherits the caller's environment. A supplied mapping, including an empty
    one, replaces it entirely. The caller supplies any variables needed for executable lookup and
    login, such as ``PATH`` and ``HOME``.

    A run-as prefix controls inheritance, and the launch wrapper applies the supplied values
    after setting ``PATH``.

    ``timeout`` is a positive finite budget in seconds from before launch through the
    ``initialize`` reply. A blocked launch can overrun it. ``None`` leaves startup unbounded.
    Failed-start cleanup uses its own waits.
    """
    return Agent(profile(agent), run_as=run_as, agent_env=agent_env, command=command,
                 ending=Ending() if ending is None else ending, timeout=timeout)


class Agent:
    """One running agent process. It may hold several sessions."""

    def __init__(self, agent_profile: AgentProfile, *, run_as: RunAs | None, agent_env: dict[str, str] | None,
                 command: Sequence[str] | None, ending: Ending, timeout: float | None = None) -> None:
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be positive and finite")
        self.profile = agent_profile
        self.run_as = run_as
        self.quota: dict | None = None
        self._ending = ending
        self._sessions: dict[str, Session] = {}
        self._sessions_lock = threading.Lock()
        self._end_lock = threading.Lock()
        self._ended = False
        self._shutdown = Shutdown()
        check_platform()
        initializing = False
        try:
            deadline = None if timeout is None else monotonic() + timeout
            self.process = spawn(command or agent_profile.command, run_as, agent_env)
            if deadline is not None and monotonic() >= deadline:
                raise RequestTimeout("timed out before initialize after acquiring the child")
            self.connection = Connection(self.process, self._on_request, self._on_notification,
                                         start_workers=False)
            self.connection.start_workers()
            initializing = True
            self.info = self.connection.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                "clientInfo": {"name": "sakshi-acp", "version": "0.1.0"},
            }, deadline=deadline)
        except BaseException as exc:
            if not hasattr(self, "process"):
                raise
            try:
                self.close()
            except AgentNotEnded as cleanup:
                raise cleanup from exc
            except BaseException as cleanup:
                raise AgentNotEnded(f"cleanup failed: {cleanup}", self.close) from exc
            if isinstance(exc, RequestTimeout):
                raise StartRefused("initialize", {"message": str(exc)}) from None
            if initializing and isinstance(exc, RpcError):
                raise StartRefused("initialize", exc.as_dict()) from None
            raise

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
        self.connection.check_request_thread()
        params = self.profile.session_params(given)
        try:
            result = self.connection.request(
                "session/new", {"cwd": cwd, "mcpServers": list(given.mcp_servers), **params})
        except RpcError as exc:
            raise StartRefused("session/new", exc.as_dict()) from None
        session_id = result.get("sessionId") if isinstance(result, dict) else None
        with self._register_session("session/new", session_id, given, on_update) as session:
            session._configure(result, model, effort)
        return session

    def load_session(self, session_id: str, cwd: str, *, model: str, effort: str, given: Given = Given(),
                     on_update: UpdateHandler | None = None) -> Session:
        """Load a session by its id in the same working directory it was started in. An id the agent
        does not know is a ``Fault``."""
        self.connection.check_request_thread()
        params = self.profile.session_params(given)
        with self._register_session("session/load", session_id, given, on_update) as session:
            try:
                result = self.connection.request("session/load", {
                    "sessionId": session.id, "cwd": cwd, "mcpServers": list(given.mcp_servers), **params})
            except RpcError as exc:
                raise self.fault(exc, []) from None
            session._configure(result or {}, model, effort)
        return session

    @contextmanager
    def _register_session(self, method: str, session_id: object, given: Given,
                          on_update: UpdateHandler | None) -> Iterator[Session]:
        # Match the plain string decoded from the wire, even when the caller supplies a subclass.
        session_id = str.__str__(session_id) if isinstance(session_id, str) else None
        if not session_id:
            raise StartRefused(method, {"message": "sessionId must be a nonempty string"})
        session = Session(self, session_id, given, on_update)
        with self._sessions_lock:
            if session_id in self._sessions:
                raise StartRefused(method, {"message": f"sessionId {session_id!r} is already registered"})
            self._sessions[session_id] = session
        try:
            yield session
        except Exception:
            with self._sessions_lock:
                if self._sessions.get(session_id) is session:
                    del self._sessions[session_id]
            raise

    def close(self) -> None:
        """Close input and wait for the started child to exit."""
        with self._end_lock:
            if self._ended:
                return
            if not hasattr(self, "process"):
                self._ended = True
                return
            connection = getattr(self, "connection", None)
            close_input = self.process.stdin.close if connection is None else connection.close_input
            self._shutdown.end(self.process, close_input, self.run_as, self._ending, retry=self.close)
            try:
                if connection is None:
                    self.process.stdout.close()
                else:
                    connection.close_stdout()
            except Exception as exc:
                raise AgentNotEnded(f"could not close launch stdout: {exc}", self.close) from exc
            self._ended = True

    def fault(self, error: RpcError, tool_calls: list[ToolCall]) -> Fault:
        return Fault(self.profile.fault_kind(error), error.as_dict(), tool_calls, self.profile.resets_at(error))

    def _on_request(self, method: str, params: dict) -> Any:
        if method == "session/request_permission":
            if not isinstance(params, dict):
                return permissions.refuse({})
            session_id = params.get("sessionId")
            if not isinstance(session_id, str) or not session_id:
                return permissions.refuse(params)
            with self.connection.active_prompt(session_id) as owner:
                if owner is not None:
                    given = cast(_Turn, owner).given
                else:
                    with self._sessions_lock:
                        session = self._sessions.get(session_id)
                    given = session.given if session is not None else None
            if given is None:
                return permissions.refuse(params)
            return permissions.answer(params, given.allowed_tools, given.denied_tools)
        raise RpcError(-32601, f"{method} is not offered by this client")

    def _on_notification(self, method: str, params: dict) -> None:
        if method == "quota/status_update":
            self.quota = params
        elif method == "session/update":
            if not isinstance(params, dict):
                return
            session_id = params.get("sessionId")
            if not isinstance(session_id, str) or not session_id:
                return
            update = params.get("update") or {}
            with self.connection.active_prompt(session_id) as owner:
                if owner is not None:
                    turn = cast(_Turn, owner)
                    turn.record(update)
                    session = turn.session
                else:
                    with self._sessions_lock:
                        session = self._sessions.get(session_id)
            if session is not None:
                session._on_update(update)


class Session:
    """One conversation with the agent, rooted in one working directory."""

    def __init__(self, agent: Agent, session_id: str, given: Given, on_update: UpdateHandler | None) -> None:
        self.agent = agent
        self.id = session_id
        self.given = given
        self.on_update = on_update
        self.models: list[str] = []
        self.efforts: list[str] = []

    def prompt(self, text: str | list[dict]) -> TurnResult:
        """Run one turn and wait for it to end, without a bound of the library's own. A failed turn
        raises ``Fault``.

        A string goes out as one text block. A list of the protocol's content blocks goes out unchanged
        and in order, with no block inspected.
        """
        connection = self.agent.connection
        connection.check_request_thread()
        turn = _Turn(self)
        blocks = [{"type": "text", "text": text}] if isinstance(text, str) else text
        try:
            result = connection.request(
                "session/prompt", {"sessionId": self.id, "prompt": blocks},
                prompt_owner=turn)
        except RpcError as exc:
            raise self.agent.fault(exc, turn.calls()) from None
        stop_reason = result.get("stopReason") if isinstance(result, dict) else None
        if not isinstance(stop_reason, str) or not stop_reason:
            error = RpcError(None, "a prompt result must contain a nonempty string stopReason")
            raise Fault("other", error.as_dict(), turn.calls())
        return TurnResult(text="".join(turn.text), stop_reason=stop_reason,
                          usage=result.get("usage"), quota=self.agent.quota, tool_calls=turn.calls(),
                          cost=turn.cost)

    def cancel(self) -> None:
        """Ask the agent to stop what the session is doing and return without waiting.

        With this handle's prompt outstanding, the cancellation is for that prompt. With another
        handle's prompt outstanding, nothing is sent. With none outstanding, the cancellation is for
        a turn the agent began, and is written ahead of any prompt sent after it.

        Raise ``CancelNotSent`` if the connection has failed or closed.
        """
        self.agent.connection.cancel_prompt(self.id, lambda owner: cast(_Turn, owner).session is self)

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
        if self.on_update is not None:
            try:
                self.on_update(update)
            except Exception:
                pass


class _Turn:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.given = session.given
        self.text: list[str] = []
        self.cost: dict | None = None
        self._calls: dict[str, ToolCall] = {}

    def record(self, update: dict) -> None:
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            text = content.get("text")
            if content.get("type") == "text" and isinstance(text, str):
                self.text.append(text)
        elif kind in ("tool_call", "tool_call_update"):
            self._record_call(update)
        elif kind == "usage_update" and update.get("cost") is not None:
            self.cost = deepcopy(update["cost"])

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
