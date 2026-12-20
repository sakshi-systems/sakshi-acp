"""Run one live turn, then confirm that the started child exited.

Not run by the unit tests. It needs the agents installed and signed in, and spends a real turn each.

    python scripts/smoke.py --agent claude --cwd DIR --model MODEL --effort EFFORT \\
        [--prefix 'sudo -n -u USER -H --' --path PATH --start-dir DIR] [--env KEY=VALUE ...]
"""

import argparse
import json
import shlex
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import sakshi_acp  # noqa: E402

PROMPT = "Create a file named hello.txt containing the single word hi. Reply with only: done"
CLOSE_RETRY_INTERVAL = 1.0


def _retry_close(owner: sakshi_acp.Agent | sakshi_acp.AgentNotEnded) -> None:
    while True:
        try:
            time.sleep(CLOSE_RETRY_INTERVAL)
            owner.close()
        except sakshi_acp.AgentNotEnded as exc:
            owner = exc
        except KeyboardInterrupt:
            continue
        else:
            return


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agent", required=True, choices=sorted(sakshi_acp.AGENTS))
    parser.add_argument("--cwd", required=True, help="the session's working directory")
    parser.add_argument("--model", required=True)
    parser.add_argument("--effort", required=True)
    parser.add_argument("--prefix", help="a run-as prefix, such as 'sudo -n -u USER -H --'")
    parser.add_argument("--path", help="the PATH under the prefix")
    parser.add_argument("--start-dir", help="a directory the prefix's user can enter")
    parser.add_argument("--env", action="append", metavar="KEY=VALUE",
                        help="repeatable agent-process environment assignment. A direct launch "
                             "inherits the caller's environment when omitted and otherwise uses "
                             "the supplied assignments as its complete environment")
    args = parser.parse_args()
    run_as = None
    if args.prefix:
        if not (args.path and args.start_dir):
            parser.error("--prefix needs --path and --start-dir")
        run_as = sakshi_acp.RunAs(tuple(shlex.split(args.prefix)), args.path, args.start_dir)

    report: dict = {"agent": args.agent}
    began = time.monotonic()
    agent = None
    cleanup_owner = None
    timing_error = None

    stage = "setup_error"
    try:
        agent_env = None if args.env is None else dict(item.split("=", 1) for item in args.env)
        agent = sakshi_acp.start(args.agent, run_as=run_as, agent_env=agent_env)
        report["agent_info"] = agent.info.get("agentInfo")
        session = agent.new_session(args.cwd, model=args.model, effort=args.effort)
        report["session"] = session.id
        stage = "turn_error"
        try:
            result = session.prompt(PROMPT)
        except sakshi_acp.Fault as fault:
            report.update(fault=fault.kind, error=fault.error)
            report["tool_calls"] = [(c.name, c.kind, c.status) for c in fault.tool_calls]
        else:
            report.update(stop_reason=result.stop_reason, text=result.text.strip(), usage=result.usage,
                          cost=result.cost, quota=result.quota is not None,
                          tool_calls=[(c.name, c.kind, c.status) for c in result.tool_calls])
    except KeyboardInterrupt as exc:
        report[stage] = f"{type(exc).__name__}: {exc}"
        raise
    except Exception as exc:
        if agent is None and isinstance(exc, sakshi_acp.AgentNotEnded):
            cleanup_owner = exc
            report["close_error"] = f"{type(exc).__name__}: {exc}"
            if (cause := exc.__cause__) is not None:
                report["setup_error"] = f"{type(cause).__name__}: {cause}"
        else:
            report[stage] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            closing = None
            if agent is not None:
                try:
                    closing = time.monotonic()
                except (Exception, KeyboardInterrupt) as exc:
                    timing_error = exc
                finally:
                    try:
                        agent.close()
                    except (Exception, KeyboardInterrupt) as exc:
                        if isinstance(exc, sakshi_acp.AgentNotEnded):
                            cleanup_owner = exc
                        elif isinstance(exc, KeyboardInterrupt):
                            cleanup_owner = agent
                        report["close_error"] = f"{type(exc).__name__}: {exc}"
            try:
                finished = time.monotonic()
            except (Exception, KeyboardInterrupt) as exc:
                finished = None
                if timing_error is None:
                    timing_error = exc
            report["seconds_to_end"] = (round(finished - closing, 2)
                                        if closing is not None and finished is not None else None)
            report["seconds"] = round(finished - began, 2) if finished is not None else None
            if timing_error is not None:
                report["timing_error"] = f"{type(timing_error).__name__}: {timing_error}"
        finally:
            try:
                report["process_returncode"] = getattr(getattr(agent, "process", None), "returncode", None)
                print(json.dumps(report, indent=1, default=str), flush=True)
            finally:
                if cleanup_owner is not None:
                    _retry_close(cleanup_owner)
    if timing_error is not None:
        raise timing_error
    if (report.get("stop_reason") == "end_turn" and "close_error" not in report
            and report["process_returncode"] is not None):
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
