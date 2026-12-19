"""Run one live turn, then verify that the recorded agent process disappeared.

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
from sakshi_acp import platforms  # noqa: E402

PROMPT = "Create a file named hello.txt containing the single word hi. Reply with only: done"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agent", required=True, choices=sorted(sakshi_acp.AGENTS))
    parser.add_argument("--cwd", required=True, help="the session's working directory")
    parser.add_argument("--model", required=True)
    parser.add_argument("--effort", required=True)
    parser.add_argument("--prefix", help="a run-as prefix, such as 'sudo -n -u USER -H --'")
    parser.add_argument("--path", help="the PATH under the prefix")
    parser.add_argument("--start-dir", help="a directory the prefix's user can enter")
    parser.add_argument("--env", action="append", default=[], metavar="KEY=VALUE",
                        help="an agent-process environment variable; repeatable")
    args = parser.parse_args()
    run_as = None
    if args.prefix:
        if not (args.path and args.start_dir):
            parser.error("--prefix needs --path and --start-dir")
        run_as = sakshi_acp.RunAs(tuple(shlex.split(args.prefix)), args.path, args.start_dir)

    report: dict = {"agent": args.agent}
    began = time.monotonic()
    agent_env = dict(item.split("=", 1) for item in args.env)
    agent = sakshi_acp.start(args.agent, run_as=run_as, agent_env=agent_env)
    stage = "setup_error"
    try:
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
    except Exception as exc:
        report[stage] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            original = agent.process_record
        except Exception as exc:
            original = None
            report["observation_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            closing = time.monotonic()
            try:
                agent.close()
            except Exception as exc:
                report["close_error"] = f"{type(exc).__name__}: {exc}"
            finally:
                report["seconds_to_end"] = round(time.monotonic() - closing, 2)

        if original is None:
            report["process_observation"] = "error" if "observation_error" in report else "missing_record"
        else:
            report.update(process_pid=original.pid, process_started=original.started)
            try:
                observed = platforms.process_reader().read(original.pid)
            except Exception as exc:
                report["process_observation"] = "error"
                report["observation_error"] = f"{type(exc).__name__}: {exc}"
            else:
                if observed is None:
                    report["process_observation"] = "absent"
                else:
                    report["observed_process_started"] = observed.started
                    report["process_observation"] = "survived" if observed == original else "reused"
        report["seconds"] = round(time.monotonic() - began, 2)
    print(json.dumps(report, indent=1, default=str))
    if (report.get("stop_reason") == "end_turn" and "close_error" not in report
            and report["process_observation"] in {"absent", "reused"}):
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
