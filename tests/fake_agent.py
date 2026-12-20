"""A scripted ACP agent for the tests: it answers each method from a scenario file and logs every
request it receives.

Usage: python fake_agent.py SCENARIO.json LOG.jsonl

A scenario maps a method to its answer: {"result": ...} or {"error": ...}. ``session/prompt`` may also
carry "updates" (session updates sent before the answer) and "ask" (a permission request sent first;
the client's answer is then sent back as an agent message chunk). With "echo_env", the initialize
answer reports the values of those environment variables as the agent process sees them.
An initialize script with "wait_for_eof" records the request and waits for EOF without replying.
"""

import json
import os
import sys

scenario = json.load(open(sys.argv[1], encoding="utf-8"))
log = open(sys.argv[2], "a", encoding="utf-8")
next_id = 1000


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def read():
    line = sys.stdin.readline()
    return json.loads(line) if line else None


def update(session_id, body):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session_id, "update": body}})


while True:
    message = read()
    if message is None:
        break
    if "method" not in message:
        continue
    log.write(json.dumps(message) + "\n")
    log.flush()
    if "id" not in message:
        continue
    method, params = message["method"], message.get("params", {})
    script = scenario.get(method, {"result": {}})
    if method == "initialize" and script.get("wait_for_eof"):
        sys.stdin.read()
        break
    if method == "initialize" and "echo_env" in scenario:
        script = {"result": {**script.get("result", {}),
                             "env": {name: os.environ.get(name) for name in scenario["echo_env"]}}}
    session_id = params.get("sessionId", "<session-id>")
    if "ask" in script:
        send({"jsonrpc": "2.0", "id": next_id, "method": "session/request_permission",
              "params": {"sessionId": session_id, **script["ask"]}})
        next_id += 1
        answer = read()
        update(session_id, {"sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": json.dumps(answer.get("result"))}})
    for body in script.get("updates", []):
        update(session_id, body)
    for notice in script.get("notices", []):
        send({"jsonrpc": "2.0", **notice})
    if "error" in script:
        send({"jsonrpc": "2.0", "id": message["id"], "error": script["error"]})
    else:
        send({"jsonrpc": "2.0", "id": message["id"], "result": script.get("result", {})})
